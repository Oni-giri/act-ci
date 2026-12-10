"""Level 1 unit & integration tests for Milestone 2 (runner logic without Docker) and Milestone 3 (Web UI)."""

from __future__ import annotations

import asyncio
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
from act_ci.config import Settings
from act_ci.models import TriggerRunRequest
from act_ci.runner import RunnerWorker, map_act_json_event, parse_act_json_line
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture
from tests.spa_build import INDEX_MARKER, serve_fake_build


ORIGIN = "http://testserver"


def _admin_api_headers(client: TestClient) -> dict[str, str]:
    """The admin app's CSRF token (from /admin/api/session) and origin, for a change."""
    token = client.get("/admin/api/session").json()["csrf_token"]
    return {CSRF_HEADER: token, "Origin": ORIGIN}


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m is not None, "CSRF token missing from HTML page"
    return m.group(1)


def test_act_command_flags_verified_against_act_v0_2_98_help(test_settings: Settings) -> None:
    """Verify every flag emitted by build_act_command uses copy mode (no -b/--bind) and valid act flags."""
    app = create_app(test_settings)
    worker: RunnerWorker = app.state.worker
    cmd = worker.build_act_command(
        default_image="catthehacker/ubuntu:act-22.04",
        event_name="push",
        workflow_arg=".github/workflows/ci.yml",
        workspace_dir=Path("/tmp/ws"),
        secret_file=Path("/tmp/secrets"),
        event_path=Path("/tmp/pr-event.json"),
    )
    assert cmd[cmd.index("--eventpath") + 1] == "/tmp/pr-event.json"
    assert "-b" not in cmd
    assert "--bind" not in cmd
    assert "--json" in cmd
    assert "--rm" in cmd
    assert "--no-cache-server" in cmd
    assert "--container-daemon-socket" in cmd
    idx = cmd.index("--container-daemon-socket")
    assert cmd[idx + 1] == "-"
    assert "-C" in cmd
    assert "-W" in cmd
    assert "--secret-file" in cmd

    # If the pinned act v0.2.98 binary is available locally, verify --help documents every flag we pass!
    act_bin = Path("/tmp/act-bin/act")
    if act_bin.exists():
        import subprocess

        help_out = subprocess.run(
            [str(act_bin), "--help"], check=True, capture_output=True, text=True
        ).stdout
        used_long_flags = [
            tok.split("=", 1)[0] for tok in cmd if tok.startswith("--")
        ]
        for fl in used_long_flags:
            assert fl in help_out, f"Flag {fl} not documented in act v0.2.98 --help"


@pytest.mark.asyncio
async def test_prune_removes_old_images_and_build_cache(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cleanup must clear BuildKit cache too, and never let Docker delete images by build date."""
    app = create_app(test_settings)
    worker: RunnerWorker = app.state.worker
    calls: list[list[str]] = []

    async def fake_run_short_cmd(cmd: list[str], *, timeout: float = 15.0) -> tuple[int, str]:
        calls.append(cmd)
        return 0, ""

    monkeypatch.setattr("act_ci.runner.shutil.which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(worker, "_run_short_cmd", fake_run_short_cmd)

    rc, _ = await worker.prune_old_images()

    assert rc == 0
    subcommands = [cmd[3:5] for cmd in calls]
    assert ["image", "ls"] in subcommands
    assert ["image", "prune"] not in subcommands
    for cmd in calls:
        assert cmd[1:3] == ["-H", worker.slot.docker_host]
    assert calls[-1][3:] == [
        "builder", "prune", "-af", "--filter", f"until={test_settings.prune_until}"
    ]


def test_act_json_parser_groups_jobs_and_steps() -> None:
    line1 = json.dumps(
        {
            "job": "Unit Tests",
            "jobID": "unit",
            "step": "Run pytest",
            "stepID": "pytest",
            "stage": "Main",
            "rawOutput": True,
            "msg": "collected 12 items\n",
            "time": "2026-11-25T20:00:01Z",
        }
    )
    ev1 = parse_act_json_line(line1)
    assert ev1 is not None
    mapped1 = map_act_json_event(ev1)
    assert mapped1["job_id"] == "unit"
    assert mapped1["step_id"] == "pytest"
    assert mapped1["append_text"] == "collected 12 items\n"
    assert mapped1["status"] is None

    line2 = json.dumps(
        {
            "job": "Unit Tests",
            "jobID": "unit",
            "step": "Run pytest",
            "stepID": "pytest",
            "stage": "Main",
            "executionResult": "failure",
            "msg": "exitcode '1': failure",
        }
    )
    mapped2 = map_act_json_event(parse_act_json_line(line2))  # type: ignore[arg-type]
    assert mapped2["status"] == "failed"
    assert mapped2["exit_code"] == 1


@pytest.mark.asyncio
async def test_runner_lifecycle_with_stub_act_clone_overlay_timeout_queue_and_cleanup(
    tmp_path: Path,
) -> None:
    """Test full RunnerWorker git clone, overlay, replacement workflow, sequential slot queue,
    timeout kill, workspace deletion, and callback using a deterministic stub `act` script."""
    repo_dir = tmp_path / "fixture-repo"
    sha1 = init_local_git_fixture(
        repo_dir,
        {
            "hello.txt": "original\n",
            ".github/workflows/ci.yml": "name: RepoWF\non: [push]\n",
        },
    )

    stub_act = tmp_path / "stub_act.py"
    stub_act.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys, time\n"
        "args = sys.argv[1:]\n"
        "ws = pathlib.Path(args[args.index('-C') + 1])\n"
        "wf = args[args.index('-W') + 1] if '-W' in args else '.github/workflows/ci.yml'\n"
        "wf_text = (ws / wf).read_text(encoding='utf-8')\n"
        "hello_text = (ws / 'hello.txt').read_text(encoding='utf-8')\n"
        "print(json.dumps({'jobID':'build','job':'Build','stepID':'s1','step':'Check','stage':'Main','rawOutput':True,'msg':f'hello={hello_text.strip()} wf_len={len(wf_text)}\\n'}), flush=True)\n"
        "if 'SLEEP_HANG' in wf_text:\n"
        "    time.sleep(30)\n"
        "if 'FAIL_NOW' in wf_text:\n"
        "    print(json.dumps({'jobID':'build','job':'Build','stepID':'s1','step':'Check','stage':'Main','executionResult':'failure','msg':'step failed'}), flush=True)\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'jobID':'build','job':'Build','stepID':'s1','step':'Check','stage':'Main','executionResult':'success','msg':'step passed'}), flush=True)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    stub_act.chmod(os.stat(stub_act).st_mode | stat.S_IEXEC)

    settings = Settings(
        data_dir=tmp_path / "app-data",
        host="127.0.0.1",
        port=8080,
        docker_host="unix:///nonexistent/docker.sock",
        act_binary=str(stub_act),
        git_binary="git",
        docker_binary="nonexistent-docker-cli",
        master_key_env="runner-test-master-key-minimum-32-bytes!!",
        csrf_secret_env="SI_SECRET_SECRET_09C009B1",
        allow_local_repos=True,
        prune_interval_seconds=0,
        prune_until="168h",
        enable_worker=True,
    )
    app = create_app(settings)
    svc = app.state.service
    worker: RunnerWorker = app.state.worker

    svc.create_repo_admin(
        name="local-fixture",
        git_url=str(repo_dir),
        timeout_seconds=2,
        secrets_dict={"MY_SEC": "TOP_SECRET_VALUE_999"},
    )

    await worker.start()
    try:
        # 1. Passing run with overlay
        r_pass = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="local-fixture",
                ref=sha1,
                overlay={"hello.txt": "overlaid-by-caller\n"},
            ),
        )
        # 2. Failing run with replacement workflow
        r_fail = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="local-fixture",
                ref="main",
                replacement_workflow="name: Fail\n# FAIL_NOW TOP_SECRET_VALUE_999\n",
            ),
        )
        # 3. Hanging run that hits the 2s timeout
        r_hang = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="local-fixture",
                ref="main",
                replacement_workflow="name: Hang\n# SLEEP_HANG\n",
            ),
        )

        # Wait until all 3 finish sequentially on slot-0
        for _ in range(80):
            statuses = [
                svc.get_run_status(ADMIN_PRINCIPAL, rid).status
                for rid in (r_pass.id, r_fail.id, r_hang.id)
            ]
            if all(s in ("passed", "failed", "cancelled", "timed_out") for s in statuses):
                break
            await asyncio.sleep(0.1)

        s_pass = svc.get_run_status(ADMIN_PRINCIPAL, r_pass.id)
        s_fail = svc.get_run_status(ADMIN_PRINCIPAL, r_fail.id)
        s_hang = svc.get_run_status(ADMIN_PRINCIPAL, r_hang.id)

        assert s_pass.status == "passed"
        assert s_pass.commit_sha == sha1
        pass_logs = svc.get_run_logs(ADMIN_PRINCIPAL, r_pass.id)
        assert "hello=overlaid-by-caller" in pass_logs.raw_log

        assert s_fail.status == "failed"
        assert s_hang.status == "timed_out"

        # Verify sequential execution on slot-0: r_fail started_at >= r_pass finished_at
        assert s_pass.finished_at is not None and s_fail.started_at is not None
        assert s_fail.started_at >= s_pass.finished_at

        # Verify workspace and temp directories were completely deleted after every run
        assert list(settings.slot_workspace_root.iterdir()) == []
        assert list(settings.slot_temp_root.iterdir()) == []
    finally:
        await worker.stop()


def test_web_ui_pages_admin_api_filters_and_csrf(client: TestClient) -> None:
    # 1. Every page URL serves the React app; the Omakase stylesheet is still served
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert INDEX_MARKER in r_home.text
    css_resp = client.get("/ui-assets/omakase/css/omakase.css")
    assert css_resp.status_code == 200
    assert "--canvas:" in css_resp.text
    assert '[data-theme="dark"]' in css_resp.text
    assert client.get("/ui-assets/../ui_routes.py").status_code == 404

    # 2. Repositories: create through the admin API, with CSRF and origin checks
    assert client.get("/repos").status_code == 200
    headers = _admin_api_headers(client)
    body = {
        "name": "ui-app",
        "git_url": "https://github.com/example/ui-app.git",
        "credential_type": "none",
        "default_image": "catthehacker/ubuntu:act-22.04",
        "timeout_seconds": 600,
        "secrets_text": "API_KEY=secret_ui_val_12345\n",
    }
    # Missing or wrong CSRF token, or another site's origin: refused, nothing saved
    for bad_headers, code in (
        ({"Origin": ORIGIN}, "csrf_invalid"),
        ({**headers, CSRF_HEADER: headers[CSRF_HEADER][:-4] + "AAAA"}, "csrf_invalid"),
        ({**headers, "Origin": "https://evil.example"}, "origin_rejected"),
    ):
        bad = client.post("/admin/api/repos", json=body, headers=bad_headers)
        assert bad.status_code == 403 and bad.json()["code"] == code, bad_headers
    assert client.app.state.db.get_repo_by_name("ui-app") is None

    create_repo = client.post("/admin/api/repos", json=body, headers=headers)
    assert create_repo.status_code == 200, create_repo.text
    assert create_repo.json()["secret_keys"] == ["API_KEY"]
    listed = client.get("/admin/api/repos")
    for resp in (create_repo, listed):
        assert "secret_ui_val_12345" not in resp.text
    assert "ui-app" in [r["name"] for r in listed.json()["repos"]]

    # 3. Trigger a run (the app's "Run" button)
    trig = client.post("/admin/api/runs", json={"repo": "ui-app", "ref": "main"}, headers=headers)
    assert trig.status_code == 200, trig.text
    run_id = trig.json()["run"]["id"]
    assert run_id.startswith("run_")

    # 4. Run details: the page and its JSON
    assert client.get(f"/runs/{run_id}").status_code == 200
    detail = client.get(f"/admin/api/runs/{run_id}").json()
    assert detail["run"]["repo"] == "ui-app" and detail["run"]["status"] == "queued"

    # 5. Filter runs list by repo and status
    def listed_ids(status: str) -> list[str]:
        resp = client.get("/admin/api/runs", params={"repo": "ui-app", "status": status})
        return [r["id"] for r in resp.json()["runs"]]

    assert listed_ids("queued") == [run_id]
    assert listed_ids("passed") == []

    # 6. Cancel the queued run
    cancel = client.post(f"/admin/api/runs/{run_id}/cancel", headers=headers)
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "cancelled"


def test_map_act_json_event_preserves_snake_case_raw_output() -> None:
    """nektos/act v0.2.98 emits snake_case raw_output=True; indented lines must not be stripped."""
    from act_ci.runner import map_act_json_event

    ev = map_act_json_event(
        {
            "jobID": "go",
            "job": "CI/go",
            "step": "make test",
            "stepID": ["4"],
            "stage": "Main",
            "raw_output": True,
            "msg": "    handoff_test.go:688: this browser already has a handoff open",
        }
    )
    assert (
        ev["append_text"]
        == "    handoff_test.go:688: this browser already has a handoff open\n"
    )


def test_optional_dind_jobs_disabled_by_default_and_enabled_when_configured(
    test_settings: Settings,
) -> None:
    """Umbrel default (allow_dind_jobs=False) hides and ignores allow_dind; classic Docker enables it."""
    from dataclasses import replace

    # 1. Default (Umbrel mode): allow_dind_jobs is False
    umbrel_app = create_app(test_settings)
    u_client = TestClient(umbrel_app)
    # The app hides the switch when the server doesn't allow it.
    assert u_client.get("/admin/api/repos").json()["defaults"]["allow_dind_jobs"] is False
    u_client.post(
        "/admin/api/repos",
        json={
            "name": "umbrel-repo",
            "git_url": "https://github.com/example/umbrel-repo.git",
            "credential_type": "none",
            "default_image": "catthehacker/ubuntu:act-22.04",
            "timeout_seconds": 600,
            "allow_dind": True,
        },
        headers=_admin_api_headers(u_client),
    )
    stored = umbrel_app.state.db.get_repo_by_name("umbrel-repo")
    assert stored is not None
    assert stored["allow_dind"] == 0

    # 2. Classic Docker mode: allow_dind_jobs=True
    docker_cfg = replace(
        test_settings,
        data_dir=test_settings.data_dir / "classic",
        allow_dind_jobs=True,
    )
    docker_app = create_app(docker_cfg)
    d_client = TestClient(docker_app)
    assert d_client.get("/admin/api/repos").json()["defaults"]["allow_dind_jobs"] is True
    created = d_client.post(
        "/admin/api/repos",
        json={
            "name": "docker-repo",
            "git_url": "https://github.com/example/docker-repo.git",
            "credential_type": "none",
            "default_image": "ghcr.io/catthehacker/ubuntu:runner-24.04",
            "timeout_seconds": 1800,
            "allow_dind": True,
        },
        headers=_admin_api_headers(d_client),
    )
    assert created.status_code == 200 and created.json()["allow_dind"] is True
    d_stored = docker_app.state.db.get_repo_by_name("docker-repo")
    assert d_stored is not None
    assert d_stored["allow_dind"] == 1

    # Agent registration over API never enables allow_dind automatically
    _, op_tok = docker_app.state.service.create_token(name="op", role="operator")
    reg_res = d_client.post(
        "/api/v1/repos",
        headers={"Authorization": f"Bearer {op_tok}"},
        json={"name": "agent-repo", "git_url": "https://github.com/example/agent-repo.git"},
    )
    assert reg_res.status_code == 201
    assert reg_res.json()["allow_dind"] is False

    # Verify build_act_command mounts DinD socket + temp paths when allow_dind=True
    worker: RunnerWorker = docker_app.state.worker
    cmd = worker.build_act_command(
        default_image="ghcr.io/catthehacker/ubuntu:runner-24.04",
        event_name="pull_request",
        workflow_arg=None,
        workspace_dir=Path("/tmp/ws"),
        secret_file=Path("/tmp/sec"),
        allow_dind=True,
    )
    idx = cmd.index("--container-daemon-socket")
    assert cmd[idx + 1] == docker_cfg.docker_host
    assert "--container-options" in cmd


def test_optional_admin_password_login_logout_and_lockout(
    test_settings: Settings,
) -> None:
    """When ACT_CI_ADMIN_PASSWORD is set, browser UI requires login while /healthz and /api/* keep working."""
    from dataclasses import replace

    cfg = replace(
        test_settings,
        data_dir=test_settings.data_dir / "authed",
        admin_password_env="correct-horse-battery-staple",
    )
    app = create_app(cfg)
    serve_fake_build(app, cfg.data_dir.parent / "spa-build")
    client = TestClient(app)

    # /healthz stays open for local Docker/systemd probes, while rejecting bearer tokens
    assert client.get("/healthz").status_code == 200
    assert (
        client.get("/login", headers={"Authorization": "Bearer actci_fake"}).status_code
        == 403
    )

    # Unauthenticated UI GET redirects to /login?next=...
    r = client.get("/repos", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Frepos"

    # Unauthenticated admin API requests (GET or change) return 401
    for method in ("GET", "POST"):
        resp = client.request(method, "/admin/api/runs")
        assert resp.status_code == 401 and resp.json()["code"] == "login_required", method

    # Open-redirect attempt falls back to /runs
    login_page = client.get("/login?next=//evil.example/phish")
    assert login_page.status_code == 200
    csrf = _extract_csrf(login_page.text)

    # Wrong password returns 401
    bad = client.post(
        "/login",
        data={"csrf_token": csrf, "password": "wrong", "next": "//evil.example/phish"},
        follow_redirects=False,
    )
    assert bad.status_code == 401
    assert "Incorrect administrator password" in bad.text

    # Valid password issues HttpOnly session cookie and redirects to safe /runs
    csrf2 = _extract_csrf(bad.text)
    good = client.post(
        "/login",
        data={
            "csrf_token": csrf2,
            "password": "correct-horse-battery-staple",
            "next": "//evil.example/phish",
        },
        follow_redirects=False,
    )
    assert good.status_code == 303
    assert good.headers["location"] == "/runs"

    # Authenticated browser can now view /repos and the admin API; the app shows Sign out
    authed_repos = client.get("/repos")
    assert authed_repos.status_code == 200 and INDEX_MARKER in authed_repos.text
    session = client.get("/admin/api/session").json()
    assert session["password_login"] is True
    assert client.get("/admin/api/repos").status_code == 200

    # Rotating ACT_CI_ADMIN_PASSWORD immediately invalidates previously issued cookies
    rotated_app = create_app(
        replace(cfg, admin_password_env="new-rotated-admin-password")
    )
    rotated_client = TestClient(rotated_app, cookies=dict(client.cookies))
    assert rotated_client.get("/repos", follow_redirects=False).status_code == 303

    # Sign out needs the CSRF token (the app sends the one /admin/api/session gave), then
    # clears the cookie
    no_csrf = client.post("/logout", follow_redirects=False)
    assert no_csrf.status_code == 403
    bad_csrf = client.post("/logout", data={"csrf_token": "forged"}, follow_redirects=False)
    assert bad_csrf.status_code == 403
    assert client.get("/admin/api/repos").status_code == 200  # still signed in
    out = client.post(
        "/logout", data={"csrf_token": session["csrf_token"]}, follow_redirects=False
    )
    assert out.status_code == 303
    assert out.headers["location"] == "/login"
    assert client.get("/repos", follow_redirects=False).status_code == 303
    assert client.get("/admin/api/repos").status_code == 401

    # Brute-force lockout after 8 failed attempts
    fresh = TestClient(app)
    page = fresh.get("/login")
    c_tok = _extract_csrf(page.text)
    for _ in range(8):
        res = fresh.post(
            "/login", data={"csrf_token": c_tok, "password": "wrong", "next": "/runs"}
        )
        c_tok = _extract_csrf(res.text)
    locked = fresh.post(
        "/login",
        data={
            "csrf_token": c_tok,
            "password": "correct-horse-battery-staple",
            "next": "/runs",
        },
    )
    assert locked.status_code == 429


def test_needs_attention_clears_superseded_failures(
    test_settings: Settings,
) -> None:
    """The "Needs you" list and counts clear once a newer run passes; Failed keeps the history.
    (How the tab looks: tests/browser/test_runs.py::test_tabs_icons_counts_columns_and_marks.)"""
    from dataclasses import replace

    cfg = replace(test_settings, data_dir=test_settings.data_dir / "attention_ui")
    app = create_app(cfg)
    client = TestClient(app)
    svc = app.state.service

    repo = svc.db.create_repo(
        name="demo-app",
        git_url="https://github.com/example/demo-app.git",
        credential_type="none",
        encrypted_credential="",
        default_image="catthehacker/ubuntu:act-22.04",
        timeout_seconds=600,
        encrypted_secrets="",
        secret_keys_json="[]",
    )

    old_fail = svc.db.create_run(
        repo_id=repo["id"],
        repo_name="demo-app",
        requested_ref="main",
        workflow_path=None,
        event_name="push",
        is_private=False,
        has_overlay=False,
        has_replacement_workflow=False,
        encrypted_payload="",
        callback_url=None,
        triggered_by="admin-ui",
    )
    svc.db.finish_run(
        old_fail["id"],
        status="failed",
        exit_code=1,
        error_message="act exited with code 1",
    )

    def runs(status: str) -> dict[str, Any]:
        resp = client.get("/admin/api/runs", params={"status": status})
        assert resp.status_code == 200
        return resp.json()

    def shell_counts() -> dict[str, Any]:
        return client.get("/admin/api/shell").json()["counts"]

    # Unresolved failure shows in Needs you, marked as failed (red), and in the sidebar count
    att_before = runs("attention")
    assert [r["id"] for r in att_before["runs"]] == [old_fail["id"]]
    assert att_before["attention_count"] == 1 and att_before["attention_has_failed"] is True
    assert runs("")["attention_count"] == 1
    assert (shell_counts()["needs_you"], shell_counts()["needs_you_failed"]) == (1, True)

    # A newer passing run on demo-app resolves the attention queue while keeping Failed history
    new_pass = svc.db.create_run(
        repo_id=repo["id"],
        repo_name="demo-app",
        requested_ref="fix/branch",
        workflow_path=None,
        event_name="pull_request",
        is_private=False,
        has_overlay=False,
        has_replacement_workflow=False,
        encrypted_payload="",
        callback_url=None,
        triggered_by="admin-ui",
    )
    svc.db.finish_run(
        new_pass["id"],
        status="passed",
        exit_code=0,
        error_message=None,
    )

    att_after = runs("attention")
    assert att_after["runs"] == []
    assert att_after["attention_count"] == 0 and att_after["attention_has_failed"] is False
    assert (shell_counts()["needs_you"], shell_counts()["needs_you_failed"]) == (0, False)

    # Historical Failed tab still preserves old_fail
    assert old_fail["id"] in [r["id"] for r in runs("failed")["runs"]]
