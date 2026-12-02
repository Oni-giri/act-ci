"""Level 1 tests for ACT-6: repository and workflow RAM/CPU limits in the UI, API and MCP."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL


def _app(tmp_path: Path, *, budgets: bool = True):
    settings: Settings = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        check_live_host_ram=False,
        metrics_sample_interval_seconds=0.0,
        docker_host="unix:///nonexistent/docker.sock",
        docker_hosts=("unix:///nonexistent/docker.sock",),
        ram_budget_mb=6144 if budgets else None,
        cpu_budget=4.0 if budgets else None,
        default_run_ram_mb=1024,
        default_run_cpus=1.0,
    )
    app = create_app(settings)
    svc = app.state.service
    repo = svc.create_repo_admin(
        name="app",
        git_url="https://github.com/example/app.git",
        credential_type="none",
        secrets_dict={"TOKEN": "keep-me"},
    )
    _, op = svc.create_token(name="op", role="operator")
    _, vw = svc.create_token(name="vw", role="viewer")
    return app, repo, op, vw


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    m = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert m
    return m.group(1)


def _mcp(client: TestClient, token: str, name: str, args: dict) -> dict:
    resp = client.post(
        "/mcp",
        headers=_h(token),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
    )
    assert resp.status_code == 200
    return resp.json()


def test_api_view_set_and_clear_repo_and_workflow_limits(tmp_path: Path) -> None:
    app, _, op, vw = _app(tmp_path)
    with TestClient(app) as client:
        view = client.get("/api/v1/repos/app/limits", headers=_h(vw)).json()
        assert view["default_ram_mb"] is None and view["default_cpus"] is None
        assert view["workflows"] == []
        assert view["order"] == ["request", "workflow", "repo", "default"]
        assert view["server"] == {
            "enforced": True,
            "ram_budget_mb": 6144,
            "cpu_budget": 4.0,
            "default_run_ram_mb": 1024,
            "default_run_cpus": 1.0,
        }

        r = client.put(
            "/api/v1/repos/app/limits", headers=_h(op), json={"ram_mb": 2048, "cpus": 2}
        )
        assert r.status_code == 200, r.text
        assert r.json()["default_ram_mb"] == 2048
        assert r.json()["default_cpus"] == 2.0

        r = client.put(
            "/api/v1/repos/app/limits",
            headers=_h(op),
            json={"workflow": "./.github/workflows/heavy.yml", "ram_mb": 4096},
        )
        assert r.status_code == 200, r.text
        assert r.json()["workflows"] == [
            {
                "workflow": ".github/workflows/heavy.yml",
                "ram_mb": 4096,
                "cpus": None,
                "updated_at": r.json()["workflows"][0]["updated_at"],
            }
        ]

        # Clearing one value of the repository defaults keeps nothing else.
        r = client.put("/api/v1/repos/app/limits", headers=_h(op), json={"cpus": 3})
        assert r.json()["default_ram_mb"] is None
        assert r.json()["default_cpus"] == 3.0

        # Clearing both values of a workflow removes it.
        r = client.put(
            "/api/v1/repos/app/limits",
            headers=_h(op),
            json={"workflow": ".github/workflows/heavy.yml", "ram_mb": None, "cpus": None},
        )
        assert r.json()["workflows"] == []

        # Viewers can't change limits; unknown repos are 404.
        assert (
            client.put("/api/v1/repos/app/limits", headers=_h(vw), json={"ram_mb": 128}).status_code
            == 403
        )
        assert client.get("/api/v1/repos/nope/limits", headers=_h(vw)).status_code == 404

        audit = [a["action"] + ":" + a["result"] for a in app.state.db.list_audit_logs()]
        assert "repos.limits.set:ok" in audit
        assert "repos.limits.set:denied:insufficient_role" in audit


def test_limits_over_the_budget_or_invalid_get_clear_errors(tmp_path: Path) -> None:
    app, _, op, _ = _app(tmp_path)
    with TestClient(app) as client:
        r = client.put("/api/v1/repos/app/limits", headers=_h(op), json={"ram_mb": 8192})
        assert r.status_code == 422
        assert "more than the server's run RAM budget of 6144 MB" in r.json()["detail"]
        r = client.put(
            "/api/v1/repos/app/limits",
            headers=_h(op),
            json={"workflow": ".github/workflows/ci.yml", "cpus": 8},
        )
        assert r.status_code == 422
        assert "more than the server's CPU budget of 4" in r.json()["detail"]
        r = client.put("/api/v1/repos/app/limits", headers=_h(op), json={"ram_mb": 10})
        assert r.status_code == 422
        r = client.put(
            "/api/v1/repos/app/limits",
            headers=_h(op),
            json={"workflow": "../escape.yml", "ram_mb": 512},
        )
        assert r.status_code == 422
        # Nothing was saved.
        view = client.get("/api/v1/repos/app/limits", headers=_h(op)).json()
        assert view["default_ram_mb"] is None and view["workflows"] == []


def test_mcp_get_and_set_limits(tmp_path: Path) -> None:
    app, _, op, vw = _app(tmp_path)
    with TestClient(app) as client:
        out = _mcp(
            client,
            op,
            "set_resource_limits",
            {"repo": "app", "workflow": ".github/workflows/ci.yml", "ram_mb": 3072, "cpus": 1.5},
        )
        assert out["result"]["isError"] is False
        got = _mcp(client, vw, "get_resource_limits", {"repo": "app"})["result"]
        wf = got["structuredContent"]["workflows"]
        assert wf[0]["workflow"] == ".github/workflows/ci.yml"
        assert wf[0]["ram_mb"] == 3072 and wf[0]["cpus"] == 1.5

        denied = _mcp(client, vw, "set_resource_limits", {"repo": "app", "ram_mb": 512})
        assert denied["error"]["data"]["http_status"] == 403
        too_big = _mcp(client, op, "set_resource_limits", {"repo": "app", "ram_mb": 99999})
        assert too_big["error"]["data"]["http_status"] == 422
        assert "ACT_CI_RAM_BUDGET_MB" in too_big["error"]["message"]
        bad = _mcp(client, op, "set_resource_limits", {"repo": "app", "memory": 512})
        assert bad["error"]["data"]["http_status"] == 422


def test_saved_limits_follow_the_order_request_workflow_repo_default(tmp_path: Path) -> None:
    app, _, op, _ = _app(tmp_path)
    svc = app.state.service
    with TestClient(app) as client:
        client.put("/api/v1/repos/app/limits", headers=_h(op), json={"ram_mb": 2048})
        client.put(
            "/api/v1/repos/app/limits",
            headers=_h(op),
            json={"workflow": ".github/workflows/heavy.yml", "ram_mb": 4096},
        )

    def limits(**kw):
        run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main", **kw))
        assert run.resources is not None
        return (
            run.resources.requested_ram_mb,
            run.resources.ram_limit_source,
            run.resources.requested_cpus,
            run.resources.cpu_limit_source,
        )

    assert limits(workflow=".github/workflows/heavy.yml", ram_mb=512) == (512, "request", 1.0, "default")
    assert limits(workflow=".github/workflows/heavy.yml") == (4096, "workflow", 1.0, "default")
    assert limits(workflow=".github/workflows/other.yml") == (2048, "repo", 1.0, "default")


def test_ui_limits_page_sets_and_clears_and_repo_edit_keeps_limits(tmp_path: Path) -> None:
    app, repo, _, _ = _app(tmp_path)
    db = app.state.db
    with TestClient(app) as client:
        page_path = f"/repos/{repo['id']}/limits"
        csrf = _csrf(client, page_path)
        page = client.get(page_path).text
        assert "How a run&#39;s limit is chosen" in page or "How a run's limit is chosen" in page
        assert "6144 MB" in page

        r = client.post(
            page_path, data={"csrf_token": csrf, "ram_mb": "2048", "cpus": "2"}, follow_redirects=False
        )
        assert r.status_code == 303 and "flash=Limits+saved" in r.headers["location"]
        r = client.post(
            page_path,
            data={
                "csrf_token": csrf,
                "workflow": ".github/workflows/ci.yml",
                "ram_mb": "3072",
                "cpus": "",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert db.get_workflow_resource_limit(repo["id"], ".github/workflows/ci.yml")["ram_mb"] == 3072

        # Over the budget: a clear error and nothing changes.
        r = client.post(
            page_path, data={"csrf_token": csrf, "ram_mb": "9000"}, follow_redirects=False
        )
        assert "error=" in r.headers["location"]
        err_page = client.get(r.headers["location"]).text
        assert "run RAM budget of 6144 MB" in err_page
        r = client.post(
            page_path, data={"csrf_token": csrf, "cpus": "nan"}, follow_redirects=False
        )
        assert "error=" in r.headers["location"]
        assert db.get_repo_by_id(repo["id"])["default_ram_mb"] == 2048

        # Saving other repository settings keeps the limits.
        csrf_repos = _csrf(client, f"/repos?edit={repo['id']}")
        r = client.post(
            f"/repos/{repo['id']}/edit",
            data={
                "csrf_token": csrf_repos,
                "name": "app",
                "git_url": "https://github.com/example/app.git",
                "credential_type": "none",
                "default_image": "catthehacker/ubuntu:act-22.04",
                "timeout_seconds": "900",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303 and "error" not in r.headers["location"]
        row = db.get_repo_by_id(repo["id"])
        assert row["timeout_seconds"] == 900
        assert row["default_ram_mb"] == 2048 and row["default_cpus"] == 2.0
        assert db.get_workflow_resource_limit(repo["id"], ".github/workflows/ci.yml")["ram_mb"] == 3072

        # Saving limits keeps the other repository settings.
        client.post(page_path, data={"csrf_token": csrf, "ram_mb": "1024"})
        row = db.get_repo_by_id(repo["id"])
        assert row["timeout_seconds"] == 900
        assert app.state.secret_box.decrypt_dict(row["encrypted_secrets"]) == {"TOKEN": "keep-me"}
        assert row["default_ram_mb"] == 1024 and row["default_cpus"] is None

        # Clearing a workflow's limits.
        client.post(page_path, data={"csrf_token": csrf, "workflow": ".github/workflows/ci.yml"})
        assert db.get_workflow_resource_limit(repo["id"], ".github/workflows/ci.yml") is None

        # The Repos page links to the limits page.
        assert f'href="/repos/{repo["id"]}/limits"' in client.get("/repos").text

        # Bearer tokens can't use the admin page.
        assert client.get(page_path, headers={"Authorization": "Bearer x"}).status_code in (401, 403)


def test_limits_page_says_when_limits_are_not_enforced(tmp_path: Path) -> None:
    app, repo, op, _ = _app(tmp_path, budgets=False)
    with TestClient(app) as client:
        page = client.get(f"/repos/{repo['id']}/limits").text
        assert "not enforced" in page
        r = client.put("/api/v1/repos/app/limits", headers=_h(op), json={"ram_mb": 20000})
        assert r.status_code == 200
        assert r.json()["server"]["enforced"] is False
