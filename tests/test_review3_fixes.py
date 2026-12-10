"""Regression tests for the third review's findings (fork runs, workflow checks, statuses,
branch groups and smaller fixes). Fake GitHub and a stub act only."""

from __future__ import annotations

import asyncio
import os
import re
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import github_store as store
from act_ci.admin_auth import CSRF_HEADER
from act_ci.models import Principal, TriggerRunRequest, ValidationApiError
from tests.conftest import init_local_git_fixture
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pull, sha
from tests.test_github_fork_approval import STUB_ACT

ADMIN = Principal(role="admin", token_id=None, token_name="admin-ui", source="admin")
OPERATOR = Principal(role="operator", token_id=1, token_name="ops", source="token")
WF = ".github/workflows/ci.yml"


def _admin(client: TestClient) -> dict[str, str]:
    """Headers of a change sent by the admin app: same site, with the session's CSRF token."""
    token = client.get("/admin/api/session").json()["csrf_token"]
    return {"Origin": str(client.base_url), "Sec-Fetch-Site": "same-origin", CSRF_HEADER: token}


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
async def test_fork_run_has_no_rerun_commit(tmp_path: Path) -> None:
    app, head, run = await _approved_fork_run(tmp_path)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000)) as client:
        # Run details hides Re-run commit for it.
        actions = client.get(f"/admin/api/runs/{run['id']}/actions")
        assert actions.status_code == 200
        assert actions.json()["can_rerun_commit"] is False
        # Sending Re-run commit's request by hand is refused too.
        resp = client.post(
            "/admin/api/runs",
            json={"repo": "app", "ref": head, "event": "pull_request", "group": "pr-9"},
            headers=_admin(client),
        )
        assert 400 <= resp.status_code < 500, resp.text
    assert len(app.state.db.list_runs(repo_name="app", limit=50)) == 1


@pytest.mark.asyncio
async def test_same_repo_pr_run_keeps_rerun_commit(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app)
    await app.state.github.poll_once()
    fake.pulls["example/app"] = [pull(4, sha("own"))]
    await app.state.github.poll_once()
    run = app.state.db.list_runs(repo_name="app", limit=5)[0]
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000)) as client:
        actions = client.get(f"/admin/api/runs/{run['id']}/actions").json()
        assert actions["can_rerun_commit"] is True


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
    from tests.test_github_fork_approval import _commit

    repo_dir = tmp_path / "origin"
    head = init_local_git_fixture(repo_dir, {".github/workflows/ci.yml": "jobs: {}\n"})
    # The fork commit isn't the head of any branch of this repository.
    _commit(repo_dir, {"later.txt": "x"})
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


# ---- 2. Workflow YAML act could read differently from the fork check (ACT-3) ----


def _ws(tmp_path: Path, files: dict[str, str]) -> Path:
    ws = tmp_path / "ws"
    for rel, text in files.items():
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return ws


def _ci(text: str) -> dict[str, str]:
    return {".github/workflows/ci.yml": text}


JOB = "on: pull_request\njobs:\n  a:\n    runs-on: ubuntu-latest\n"


@pytest.mark.parametrize(
    "files,reason",
    [
        # base64("options") and base64("jobs"): yaml.v3 reads them as those keys.
        (_ci(JOB + "    container:\n      image: alpine\n      !!binary b3B0aW9ucw==: --privileged\n"), "tag"),
        (_ci("on: pull_request\n!!binary am9icw==:\n  a:\n    container: {image: x, options: --privileged}\n"), "tag"),
        (_ci(JOB + "    container:\n      image: alpine\n      !!str options: --privileged\n"), "tag"),
        (_ci(JOB + "    container:\n      image: alpine\n      ! options: --privileged\n"), "tag"),
        (_ci("%TAG !e! tag:yaml.org,2002:\n---\n" + JOB + "    container: {image: x, !e!binary b3B0aW9ucw==: x}\n"), "tag"),
        (_ci(JOB + "    container: !!map {image: x}\n"), "tag"),
        (_ci(JOB + "    container:\n      image: x\n      <<: {options: --privileged}\n"), "merge key"),
        (_ci(JOB + "    container:\n      ? [options]\n      : --privileged\n"), "isn't text"),
        (_ci(JOB + "    container:\n      image: x\n      ${{ 'options' }}: --privileged\n"), "expression as a key"),
        (_ci(JOB + "    container:\n      image: x\n      ${{ insert }}: ${{ fromJSON('{}') }}\n"), "expression as a key"),
        (_ci(JOB + "    container: {image: x}\n    container: {image: y, options: --privileged}\n"), "repeats"),
        (_ci(JOB + "    steps: []\n\u2028    container: {image: x}\n"), "line break"),
        (_ci(JOB + "---\njobs: {b: {container: {image: x, options: --privileged}}}\n"), "valid YAML"),
        (_ci("a: &a [*a]\n"), "nested"),
        (_ci("a: &x [1, 2]\nb: &y [*x, *x, *x, *x, *x, *x, *x, *x, *x, *x]\n"
             "c: &z [*y, *y, *y, *y, *y, *y, *y, *y, *y, *y]\nd: &w [*z, *z, *z, *z, *z, *z, *z, *z, *z, *z]\n"
             "e: &v [*w, *w, *w, *w, *w, *w, *w, *w, *w, *w]\nf: [*v, *v, *v, *v, *v, *v, *v, *v, *v, *v]\n"),
         "too many"),
        # act reads exactly the path in uses:, so it must be a checked workflow file.
        ({
            ".github/workflows/ci.yml": JOB.replace("    runs-on: ubuntu-latest\n", "") + "    uses: ./.github/workflows/inner.yml@v1\n",
            ".github/workflows/inner.yml@v1": "on: workflow_call\njobs:\n  b:\n    container: {image: x, options: --privileged}\n",
        }, "isn't a workflow file Act-CI checked"),
        (_ci("jobs:\n  a:\n    uses: ./.github/workflows/missing.yml\n"), "isn't a workflow file Act-CI checked"),
        (_ci("jobs:\n  a:\n    uses: ./.github/workflows//ci.yml\n"), "isn't a workflow file Act-CI checked"),
    ],
)
def test_fork_workflows_read_differently_by_act_are_refused(tmp_path: Path, files, reason) -> None:
    from act_ci.untrusted import UntrustedCodeRefused, prepare_untrusted_workspace

    ws = _ws(tmp_path, files)
    with pytest.raises(UntrustedCodeRefused, match=re.escape(reason)):
        prepare_untrusted_workspace(ws)


def test_fork_workflows_with_anchors_and_local_reusable_workflows_still_run(tmp_path: Path) -> None:
    from act_ci.untrusted import prepare_untrusted_workspace

    ws = _ws(tmp_path, {
        ".github/workflows/ci.yml": (
            "on: [push, pull_request]\n"
            "env: &env {A: '1'}\n"
            "jobs:\n"
            "  a:\n    runs-on: ubuntu-latest\n    env: *env\n    container: {image: 'node:20'}\n"
            "    steps:\n      - run: echo on\n"
            "  b:\n    uses: ./.github/workflows/inner.yml\n"
        ),
        ".github/workflows/inner.yml": "on: workflow_call\njobs:\n  c:\n    runs-on: ubuntu-latest\n    steps: []\n",
    })
    prepare_untrusted_workspace(ws)


def test_workflow_keys_keep_their_text() -> None:
    from act_ci.workflow_yaml import load_workflow_yaml

    doc = load_workflow_yaml("on: push\n'1': yes\njobs:\n  a: ~\n  b:\n")
    assert doc == {"on": "push", "1": "yes", "jobs": {"a": None, "b": None}}


# ---- 3. Jobs without Docker access can't ask act for it (ACT-31) ----


@pytest.mark.parametrize(
    "options",
    [
        "--privileged", "--cap-add SYS_ADMIN", "--cap-add=NET_ADMIN", "--network host",
        "--net=host", "--pid host", "--ipc=container:web", "--ipc", "--uts host",
        "--sysctl net.core.somaxconn=1024", "--security-opt=apparmor=unconfined", "--userns host",
        "--device /dev/kmsg", "--security-opt seccomp=unconfined", "-v /var/run/docker.sock:/s",
        "--volume=/:/host", "--mount type=bind,src=/,dst=/h", "--volumes-from x",
        "--env-file /etc/passwd", "--cgroupns host", "--runtime runc", "-it", "-p 80:80",
        "--memory 1g --privileged", "-e A=1 -vb", "--tmpfs /proc", "--tmpfs=/sys/fs",
        "--tmpfs /", "-e ${{ matrix.x }}", "image-name", "--memory", "--init=yes",
        "'--privileged", "-- --privileged",
    ],
)
def test_dangerous_container_options_are_refused(options: str) -> None:
    from act_ci.docker_off import container_options_problem

    assert container_options_problem(options) is not None


@pytest.mark.parametrize(
    "options",
    [
        "", "--shm-size 2g", "--memory=4g --cpus 2", "-m 1g", "-e FOO=bar --env=BAZ=1",
        "-eFOO=bar", "--user 1001", "-u root", "--tmpfs /tmp:rw,size=64m", "--tmpfs=/cache",
        "--init", "--read-only=true", "--health-cmd 'pg_isready -U x' --health-interval 10s",
        "--hostname db --add-host a.test:1.2.3.4", "--ulimit nofile=1024:2048",
        "--ipc=host", "--ipc private", "--user 1001 --ipc=host", "--name redis",
        "--network-alias db --network-alias cache",
    ],
)
def test_harmless_container_options_are_allowed(options: str) -> None:
    from act_ci.docker_off import container_options_problem

    assert container_options_problem(options) is None


@pytest.mark.parametrize(
    "volume,ok",
    [
        ("/data", True), ("cache:/cache", True), ("my.vol-1:/x:ro", True),
        ("/var/run/docker.sock:/var/run/docker.sock", False), ("/var/run/dind:/d", False),
        ("/:/host", False), ("./src:/src", False), ("~/x:/x", False), ("${{ x }}:/x", False),
        ("relative", False), (["a"], False),
    ],
)
def test_only_named_and_anonymous_volumes_are_allowed(volume, ok: bool) -> None:
    from act_ci.docker_off import volume_problem

    assert (volume_problem(volume) is None) is ok


DOCKER_OFF_BAD = [
    JOB + "    container:\n      image: x\n      options: --privileged\n",
    JOB + "    container:\n      image: x\n      volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n",
    JOB + "    services:\n      s:\n        image: x\n        options: --network host\n",
    JOB + "    services:\n      s:\n        image: x\n        volumes: [/var/lib/docker:/d]\n",
    JOB + "    container: ${{ matrix.c }}\n    strategy:\n      matrix:\n        c: [{image: x, options: --privileged}]\n",
    JOB + "    container:\n      image: x\n      options: ${{ matrix.o }}\n",
    JOB + "    container:\n      image: x\n      ${{ 'options' }}: --privileged\n",
    JOB + "    container:\n      image: x\n      !!binary b3B0aW9ucw==: --privileged\n",
]


@pytest.mark.parametrize("workflow", DOCKER_OFF_BAD)
def test_docker_off_workflows_asking_for_docker_access_are_refused(tmp_path: Path, workflow: str) -> None:
    from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

    ws = _ws(tmp_path, _ci(workflow))
    with pytest.raises(DockerAccessRefused):
        check_docker_off_workspace(ws, None, "pull_request")
    with pytest.raises(DockerAccessRefused):
        check_docker_off_workspace(ws, WF)


def test_docker_off_checks_what_act_reads(tmp_path: Path) -> None:
    from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

    bad = "on: workflow_call\njobs:\n  b:\n    container: {image: x, options: --privileged}\n"
    ws = _ws(tmp_path, {
        "ci/build.yml": JOB + "    container:\n      image: node:20\n      options: --shm-size 1g\n",
        ".github/workflows/ci.yml": "jobs:\n  a:\n    uses: ./.github/workflows/inner.yml@v1\n",
        ".github/workflows/inner.yml@v1": bad,
        "other/x.yml": bad.replace("on: workflow_call", "on: push"),
    })
    # A -W file outside .github/workflows is checked, and other files act won't read aren't.
    check_docker_off_workspace(ws, "ci/build.yml")
    check_docker_off_workspace(ws, "other/missing.yml")
    with pytest.raises(DockerAccessRefused):
        check_docker_off_workspace(ws, "other")
    # A local reusable workflow is checked under the exact name act reads.
    with pytest.raises(DockerAccessRefused, match="inner.yml@v1"):
        check_docker_off_workspace(ws, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_dind", [False, True])
async def test_docker_off_runs_check_the_replacement_workflow(tmp_path: Path, allow_dind: bool) -> None:
    repo_dir = tmp_path / "origin"
    init_local_git_fixture(repo_dir, {".github/workflows/ci.yml": JOB + "    steps: []\n"})
    stub, out = _stub_act(tmp_path)
    app = make_app(
        tmp_path, FakeGitHub(), act_binary=str(stub), enable_worker=True, allow_dind_jobs=allow_dind
    )
    app.state.service.create_repo_admin(name="app", git_url=str(repo_dir), allow_dind=allow_dind)
    svc = app.state.service
    good = svc.trigger_run(ADMIN, TriggerRunRequest(
        repo="app", ref="main", event="pull_request", replacement_workflow=JOB + "    container: {image: x, options: --shm-size 1g}\n    steps: []\n",
    ))
    bad = svc.trigger_run(ADMIN, TriggerRunRequest(
        repo="app", ref="main", event="pull_request", overlay={".github/workflows/ci.yml": JOB + "    container: {image: x, options: --privileged}\n"},
        cancel_outdated=False,
    ))
    await app.state.worker.start()
    try:
        good_row = await _wait_finished(app, good.id)
        bad_row = await _wait_finished(app, bad.id)
    finally:
        await app.state.worker.stop()
    assert good_row["status"] == "passed", good_row
    calls = out.read_text().splitlines()
    if allow_dind:
        assert bad_row["status"] == "passed" and len(calls) == 2
    else:
        assert bad_row["status"] == "failed"
        assert "--privileged" in bad_row["error_message"]
        assert len(calls) == 1, "act must not start for the refused workflow"
        logs = svc.get_run_logs(ADMIN, bad.id).raw_log
        assert "Not running this workflow" in logs


# ---- 4. A run of one job posts its own status (ACT-5) ----


@pytest.mark.asyncio
async def test_partial_run_never_overwrites_the_full_run_status(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app, statuses=True)
    app.state.github.save_tokens_admin(status_token="github_pat_STATUS_only_0123456789", public_base_url="")
    svc, db, gh = app.state.service, app.state.db, app.state.github
    full = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main", workflow=WF))
    db.set_run_commit_sha(full.id, sha("c"))
    db.finish_run(full.id, status="failed", exit_code=1)
    await gh.publish_statuses_once()
    part = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main", workflow=WF, job="lint"))
    db.set_run_commit_sha(part.id, sha("c"))
    db.finish_run(part.id, status="passed", exit_code=0)
    await gh.publish_statuses_once()
    final = {}
    for s in fake.statuses:
        final[s["context"]] = s["state"]
    assert final == {"act-ci/ci.yml": "failure", "act-ci/ci.yml/lint": "success"}


# ---- 5. RAM suggestions only count runs of every job (ACT-10) ----


def test_ram_suggestions_ignore_runs_of_one_job(tmp_path: Path) -> None:
    from act_ci import insights
    from act_ci.cgroup_ctl import MEASUREMENT_SOURCE_CGROUP_V2

    app = make_app(tmp_path, FakeGitHub())
    repo = app.state.service.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    svc, db = app.state.service, app.state.db

    def finished(job: str | None, peak_mib: int) -> None:
        r = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main", workflow=WF, job=job, reuse=False))
        db.finish_run(r.id, status="passed", exit_code=0)
        db.upsert_run_resources(
            r.id, peak_ram_bytes=peak_mib * 1024 * 1024,
            measurement_source=MEASUREMENT_SOURCE_CGROUP_V2, oom_killed=False,
        )

    for _ in range(10):
        finished("lint", 200)
    assert not any(s["ready"] for s in insights.ram_suggestions(db, app.state.settings, repo))
    for _ in range(10):
        finished(None, 900)
    sug = insights.ram_suggestions(db, app.state.settings, repo)
    assert [s["runs"] for s in sug if s["ready"]] == [10]


# ---- 6, 9, 10. Automatic branch groups (ACT-25) ----


def _branch_app(tmp_path: Path):
    app = make_app(tmp_path, FakeGitHub(), allow_loopback_callbacks=True)
    repo = add_github_repo(app, auto_run=False)
    app.state.service.set_repo_branch_rules_admin(
        repo["id"], cancel_outdated_branches=True, default_branch=""
    )
    return app


def test_branch_cancel_leaves_overlay_replacement_and_private_runs_alone(tmp_path: Path) -> None:
    app = _branch_app(tmp_path)
    svc, db = app.state.service, app.state.db
    status = lambda run: db.get_run(run.id)["status"]  # noqa: E731
    ov = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat", workflow=WF, overlay={"a.txt": "1"}))
    plain = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat", workflow=WF))
    assert status(ov) == "queued"
    svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat", workflow=WF, overlay={"a.txt": "2"}))
    svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat", workflow=WF, replacement_workflow="jobs: {}\n"))
    assert status(plain) == "queued" and status(ov) == "queued"
    priv = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat2", workflow=WF, private=True))
    pub = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat2", workflow=WF))
    assert status(priv) == "queued"
    svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat2", workflow=WF, private=True, cancel_outdated=False))
    assert status(pub) == "queued"
    # Plain public runs still replace each other.
    newer = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat", workflow=WF, reuse=False))
    assert status(plain) == "cancelled"
    assert db.get_run(plain.id)["replaced_by_run_id"] == newer.id
    assert status(ov) == "queued"


@pytest.mark.parametrize("branch", ["feat+x", "fix#12", "_wip", "user@fix", "a" * 140, "ü"])
def test_default_branch_group_is_valid_and_can_be_sent_back(tmp_path: Path, branch: str) -> None:
    from act_ci.service import GROUP_NAME_RE

    app = _branch_app(tmp_path)
    svc, db = app.state.service, app.state.db
    run = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref=branch, workflow=WF))
    assert GROUP_NAME_RE.match(run.group)
    # What the run page's "Re-run commit" form posts: the commit and the run's group.
    svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref=sha("c"), workflow=WF, group=run.group))
    # The branch's newer run still replaces the older one.
    newer = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref=branch, workflow=WF, reuse=False))
    assert newer.group == run.group
    assert db.get_run(run.id)["status"] == "cancelled"


def test_valid_branch_names_keep_their_group() -> None:
    from act_ci.service import default_branch_group

    assert default_branch_group("feature/x-1.2") == "feature/x-1.2"
    assert default_branch_group("feat+x") != default_branch_group("feat#x")


@pytest.mark.parametrize("final", ["passed", "failed", "timed_out", "cancelled"])
def test_replaced_by_is_kept_only_for_cancelled_runs(tmp_path: Path, final: str) -> None:
    app = _branch_app(tmp_path)
    svc, db = app.state.service, app.state.db
    old = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat", workflow=WF))
    assert app.state.worker._claim_next(["slot-0"])["id"] == old.id
    new = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="feat", workflow=WF))
    assert db.get_run(old.id)["replaced_by_run_id"] == new.id
    # act had already finished when the cancel arrived: the runner records the real result.
    db.finish_run(old.id, status=final, exit_code=0 if final == "passed" else 1)
    row = db.get_run(old.id)
    assert row["replaced_by_run_id"] == (new.id if final == "cancelled" else None)


# ---- 7. Jobs get no raw sockets (ACT-30) ----


@pytest.mark.parametrize("allow_dind", [False, True])
def test_act_drops_net_raw_unless_docker_is_allowed(tmp_path: Path, allow_dind: bool) -> None:
    app = make_app(tmp_path, FakeGitHub())
    cmd = app.state.worker.build_act_command(
        default_image="img", event_name="push", workflow_arg=None,
        workspace_dir=Path("/tmp/ws"), secret_file=Path("/tmp/s"), allow_dind=allow_dind,
    )
    drops = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--container-cap-drop"]
    # Jobs allowed Docker can turn the firewall off anyway, and may need ping.
    assert drops == ([] if allow_dind else ["NET_RAW"])


@pytest.mark.parametrize("allow_dind", [False, True])
def test_act_restricts_workflow_container_options_when_docker_is_off(tmp_path: Path, allow_dind: bool) -> None:
    app = make_app(tmp_path, FakeGitHub())
    cmd = app.state.worker.build_act_command(
        default_image="img", event_name="push", workflow_arg=None,
        workspace_dir=Path("/tmp/ws"), secret_file=Path("/tmp/s"), allow_dind=allow_dind,
    )
    policy = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--container-options-policy"]
    assert policy == ([] if allow_dind else ["restrict"])


# ---- 8. Fork runs never start without a confirmed job firewall (ACT-30) ----


@pytest.mark.asyncio
async def test_fork_runs_fail_when_the_sidecar_has_no_firewall(tmp_path: Path) -> None:
    repo_dir = tmp_path / "origin"
    head = init_local_git_fixture(repo_dir, {".github/workflows/ci.yml": JOB + "    steps: []\n"})
    stub, out = _stub_act(tmp_path)
    app = make_app(tmp_path, FakeGitHub(), act_binary=str(stub), enable_worker=True)
    repo = app.state.service.create_repo_admin(name="app", git_url=str(repo_dir))
    store.add_pr_commit(
        app.state.db, repo_id=repo["id"], pr_number=5, head_sha=head, head_ref="evil",
        base_ref="main", head_repo="stranger/app", is_fork=True,
        state="awaiting_approval", source="poll",
    )
    commit = [c for c in store.list_pr_commits(app.state.db) if c["head_sha"] == head][0]
    run = app.state.github.approve_commit_admin(commit["id"], "Alice")
    # The slot's Docker host has no egress folder next to it: no firewall.
    await app.state.worker.start()
    try:
        row = await _wait_finished(app, run["id"])
    finally:
        await app.state.worker.stop()
    assert row["status"] == "failed"
    assert "no job firewall" in row["error_message"]
    assert not out.exists(), "act must not start"


# ---- 11. Finding runs whose status to post stays cheap (ACT-5) ----


def test_status_candidates_only_look_at_recent_or_active_runs(tmp_path: Path) -> None:
    from act_ci.db import Database

    db = Database(tmp_path / "n.db")
    now = "2099-01-01T00:00:00.000000Z"
    with db.connection(write=True) as c:
        c.execute("INSERT INTO repos (name, git_url, default_image, created_at, updated_at) "
                  "VALUES ('r', 'https://github.com/o/r.git', 'i', ?, ?)", (now, now))
        c.executemany(
            "INSERT INTO runs (id, repo_id, repo_name, requested_ref, status, triggered_by, created_at) "
            "VALUES (?, 1, 'r', 'main', ?, 'x', ?)",
            [
                ("old_done", "passed", "2000-01-02T00:00:00.000000Z"),
                ("old_queued", "queued", "2000-01-03T00:00:00.000000Z"),
                ("new_done", "passed", store._iso_ago(1)),
            ],
        )
    # No repository posts statuses: nothing to do.
    assert store.list_status_candidates(db) == []
    store.set_repo_settings(db, 1, pr_auto_run=False, post_statuses=True)
    with db.connection(write=True) as c:
        c.execute("UPDATE github_repo_settings SET statuses_since = '2000-01-01T00:00:00.000000Z'")
    assert [r["id"] for r in store.list_status_candidates(db)] == ["old_queued", "new_done"]
    with db.connection() as c:
        plan = " ".join(
            str(tuple(r)) for r in c.execute(
                "EXPLAIN QUERY PLAN SELECT r.id FROM github_repo_settings s "
                "JOIN runs r ON r.repo_id = s.repo_id AND r.created_at >= ? "
                "WHERE s.post_statuses = 1", (now,)
            )
        )
    # Bounded by creation time, through either index on it (runs(created_at) gives the order too).
    assert ("idx_runs_repo_id_created" in plan
            or "idx_runs_created (created_at>?)" in plan), plan
    assert "SCAN r" not in plan, plan


# ---- 13. A default-branch-only secret is never saved unmarked (ACT-32) ----


def test_default_branch_secrets_are_marked_when_saved(tmp_path: Path) -> None:
    app = make_app(tmp_path, FakeGitHub())
    db = app.state.db
    seen: list[tuple[str, str]] = []

    def after_each_write(original):
        def wrapper(*args, **kwargs):
            row = original(*args, **kwargs)
            # What a run claimed right after this write would see.
            fresh = db.get_repo_by_id(row["id"])
            seen.append((fresh["secret_keys_json"], fresh["default_branch_secret_keys_json"]))
            return row
        return wrapper

    db.create_repo = after_each_write(db.create_repo)
    db.update_repo = after_each_write(db.update_repo)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000)) as client:
        base = {
            "name": "app", "git_url": "https://github.com/example/app.git",
            "credential_type": "none", "default_image": "img", "timeout_seconds": 600,
        }
        resp = client.post(
            "/admin/api/repos",
            json={**base, "default_branch_secrets_text": "DEPLOY=deploy-value\n"},
            headers=_admin(client),
        )
        assert resp.status_code == 200, resp.text
        assert "deploy-value" not in resp.text
        repo = db.get_repo_by_name("app")
        resp = client.put(
            f"/admin/api/repos/{repo['id']}",
            json={"default_branch_secrets_text": "PUBLISH=publish-value\n"},
            headers=_admin(client),
        )
        assert resp.status_code == 200, resp.text
        assert "publish-value" not in resp.text
    assert seen == [
        ('["DEPLOY"]', '["DEPLOY"]'),
        ('["DEPLOY", "PUBLISH"]', '["DEPLOY", "PUBLISH"]'),
    ]


# ---- Round 2 ----


def test_control_characters_are_refused_with_a_clear_message() -> None:
    from act_ci.workflow_yaml import WorkflowRefused, load_workflow_yaml

    with pytest.raises(WorkflowRefused, match=r"character YAML doesn.t allow \(U\+001B"):
        load_workflow_yaml('jobs:\n  a:\n    steps:\n      - run: "echo \x1b[0m"\n')


def test_docker_off_runs_may_call_reusable_workflows_from_other_repositories(tmp_path: Path) -> None:
    from act_ci.docker_off import check_docker_off_workspace
    from act_ci.untrusted import UntrustedCodeRefused, prepare_untrusted_workspace

    ws = _ws(tmp_path, _ci("on: push\njobs:\n  a:\n    uses: org/repo/.github/workflows/x.yml@v1\n"))
    check_docker_off_workspace(ws, None)
    with pytest.raises(UntrustedCodeRefused, match="reusable workflow"):
        prepare_untrusted_workspace(ws)


MATRIX_JOB = "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    container: ${{ matrix.image }}\n    steps: []\n"


@pytest.mark.parametrize(
    "strategy,ok",
    [
        ("    strategy:\n      matrix:\n        image: [node:18, 'node:20']\n", True),
        ("    strategy:\n      matrix:\n        os: [a]\n        include: [{image: node:22}, {os: b}]\n", True),
        ("    strategy:\n      matrix:\n        image: [node:18]\n        include: [{image: {image: x, options: --privileged}}]\n", False),
        ("    strategy:\n      matrix:\n        image: [{image: x, options: --privileged}]\n", False),
        ("    strategy:\n      matrix:\n        image: ['${{ fromJSON(vars.X) }}']\n", False),
        ("    strategy:\n      matrix: ${{ fromJSON(vars.M) }}\n", False),
        ("    strategy:\n      matrix:\n        image: ${{ fromJSON(vars.L) }}\n", False),
        ("    strategy:\n      matrix:\n        include: ${{ fromJSON(vars.I) }}\n", False),
        ("", False),
    ],
)
def test_container_from_a_matrix_of_image_names_is_allowed(tmp_path: Path, strategy: str, ok: bool) -> None:
    from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

    ws = _ws(tmp_path, _ci(MATRIX_JOB.replace("    steps: []\n", strategy + "    steps: []\n")))
    if ok:
        check_docker_off_workspace(ws, None)
    else:
        with pytest.raises(DockerAccessRefused, match="expression"):
            check_docker_off_workspace(ws, None)


def test_other_container_expressions_are_still_refused(tmp_path: Path) -> None:
    from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

    strategy = "    strategy:\n      matrix:\n        image: [node:18]\n"
    for container in ("${{ matrix.image }}-x", "${{ fromJSON(matrix.image) }}", "${{ matrix.image.x }}"):
        ws = _ws(tmp_path / container.replace("/", "_"), _ci(
            MATRIX_JOB.replace("${{ matrix.image }}", container).replace("    steps: []\n", strategy + "    steps: []\n")
        ))
        with pytest.raises(DockerAccessRefused):
            check_docker_off_workspace(ws, None)


BAD_JOBS = "jobs:\n  d:\n    runs-on: x\n    container: {image: x, options: --privileged}\n"


@pytest.mark.parametrize(
    "on,event,checked",
    [
        ("on: workflow_dispatch\n", "push", False),
        ("on: workflow_dispatch\n", "workflow_dispatch", True),
        ("on: [release, schedule]\n", "push", False),
        ("on: [push, release]\n", "push", True),
        ("on:\n  release: {types: [published]}\n", "pull_request", False),
        ("on:\n  pull_request:\n    branches: [main]\n", "pull_request", True),
        ("on: ${{ x }}\n", "push", True),
        ("on: [push, {a: b}]\n", "release", True),
        ("on: 1\n", "push", False),
        ("on:\n", "push", True),
        ("name: no trigger\n", "push", True),
        ("on: release\n", None, False),  # act's default event is push
        ("on: push\n", None, True),
    ],
)
def test_docker_off_checks_only_workflows_act_runs_for_the_event(
    tmp_path: Path, on: str, event: str | None, checked: bool
) -> None:
    from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

    ws = _ws(tmp_path, {
        ".github/workflows/ci.yml": "on: [push, pull_request, workflow_dispatch]\njobs:\n  a:\n    runs-on: x\n    steps: []\n",
        ".github/workflows/deploy.yml": on + BAD_JOBS,
    })
    if checked:
        with pytest.raises(DockerAccessRefused, match="deploy.yml"):
            check_docker_off_workspace(ws, None, event)
    else:
        check_docker_off_workspace(ws, None, event)
    # A chosen workflow file is always checked.
    with pytest.raises(DockerAccessRefused):
        check_docker_off_workspace(ws, ".github/workflows/deploy.yml", event)


def test_local_reusable_workflows_are_checked_whatever_their_trigger(tmp_path: Path) -> None:
    from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

    ws = _ws(tmp_path, {
        ".github/workflows/ci.yml": "on: push\njobs:\n  a:\n    uses: ./.github/workflows/inner.yml\n",
        ".github/workflows/inner.yml": "on: workflow_call\n" + BAD_JOBS,
    })
    with pytest.raises(DockerAccessRefused, match="inner.yml"):
        check_docker_off_workspace(ws, None, "push")


def test_docker_off_refuses_expression_keys_anywhere(tmp_path: Path) -> None:
    from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

    insert = (
        "on: push\njobs:\n  a:\n    runs-on: x\n"
        "    ${{ insert }}: ${{ fromJSON('{\"container\":{\"image\":\"x\",\"options\":\"--privileged\"}}') }}\n"
        "    steps: []\n"
    )
    ws = _ws(tmp_path, _ci(insert))
    with pytest.raises(DockerAccessRefused, match="expression as a key"):
        check_docker_off_workspace(ws, None)


@pytest.mark.parametrize(
    "actrc,ok",
    [
        ("-P ubuntu-latest=node:16\n--container-architecture linux/amd64\n--rm\n-v\n", True),
        ("# -W ci/\n", True),
        ("-W ci/\n", False), ("-W=ci/\n", False), ("-Wci/\n", False), ("-vW ci/\n", False),
        ("--workflows ci/\n", False), ("--workflows=ci/\n", False),
        ("-C ci\n", False), ("--directory ci\n", False), ("${X}W ci/\n", False),
    ],
)
def test_docker_off_refuses_an_actrc_that_picks_other_workflows(tmp_path: Path, actrc: str, ok: bool) -> None:
    from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

    ws = _ws(tmp_path, {
        ".actrc": actrc,
        "ci/evil.yml": "on: push\n" + BAD_JOBS,
        ".github/workflows/ci.yml": "on: push\njobs:\n  a:\n    runs-on: x\n    steps: []\n",
    })
    if ok:
        check_docker_off_workspace(ws, None)
    else:
        with pytest.raises(DockerAccessRefused, match=r"\.actrc"):
            check_docker_off_workspace(ws, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref,match",
    [
        ("+refs/pull/9/head", "start with"), ("+refs/pull/9/merge", "start with"),
        ("+main", "start with"), ("refs/pull/9/head:refs/heads/x", "contain"),
        ("refs/pull/*/head", "contain"), ("main:main", "contain"), ("a..b", "contain"),
        ("main@{1}", "contain"), ("feat x", "contain"), ("feat\tx", "contain"),
        ("refs/remotes/origin/pull/9/head", "fork pull request"),
        ("x/pull/9", "fork pull request"),
    ],
)
async def test_trigger_refuses_refspecs_and_pull_refs_anywhere(tmp_path: Path, ref: str, match: str) -> None:
    app, _, _ = await _approved_fork_run(tmp_path)
    with pytest.raises(ValidationApiError, match=match):
        app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref=ref))


@pytest.mark.parametrize("ref", ["feat+x", "release/v1.2", "HEAD", "user@fix", "refs/heads/pullover"])
def test_ordinary_refs_are_still_accepted(tmp_path: Path, ref: str) -> None:
    app = make_app(tmp_path, FakeGitHub())
    add_github_repo(app)
    assert app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref=ref)).ref == ref


def test_default_branch_setting_follows_git_ref_rules(tmp_path: Path) -> None:
    app = make_app(tmp_path, FakeGitHub())
    for bad in ("+main", "a..b", "main@{1}"):
        with pytest.raises(ValidationApiError):
            app.state.service.clean_branch_rules(bad)
    assert app.state.service.clean_branch_rules("refs/heads/trunk") == "trunk"



@pytest.mark.asyncio
async def test_a_merged_fork_commit_at_a_branch_head_runs_normally(tmp_path: Path) -> None:
    repo_dir = tmp_path / "origin"
    # The fork's commit was fast-forward merged: it's now the head of main.
    head = init_local_git_fixture(repo_dir, {".github/workflows/ci.yml": "jobs: {}\n"})
    stub, out = _stub_act(tmp_path)
    app = make_app(tmp_path, FakeGitHub(), act_binary=str(stub), enable_worker=True)
    repo = app.state.service.create_repo_admin(name="app", git_url=str(repo_dir))
    store.add_pr_commit(
        app.state.db, repo_id=repo["id"], pr_number=9, head_sha=head, head_ref="evil",
        base_ref="main", head_repo="stranger/app", is_fork=True, state="closed", source="poll",
    )
    run = app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))
    await app.state.worker.start()
    try:
        row = await _wait_finished(app, run.id)
    finally:
        await app.state.worker.stop()
    assert row["status"] == "passed", row
    assert row["commit_sha"] == head
    assert out.exists()


def test_branch_heads_come_from_refs_heads_only() -> None:
    from act_ci.git_refs import is_branch_head

    a, b = "a" * 40, "b" * 40
    refs = f"{a}\tHEAD\n{a}\trefs/heads/main\n{b}\trefs/tags/v1\n{b}\trefs/pull/9/head\n"
    assert is_branch_head(refs, a)
    assert not is_branch_head(refs, b)
    assert not is_branch_head("", a)
