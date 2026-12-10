"""Level 1 tests for ACT-6: repository and workflow RAM/CPU limits in the UI, API and MCP."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests import spa_build
from tests.admin_api_client import AdminApi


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


def test_admin_limits_set_and_clear_and_repo_edit_keeps_limits(tmp_path: Path) -> None:
    """The Limits and Repositories pages save through /admin/api."""
    app, repo, _, _ = _app(tmp_path)
    spa_build.serve_fake_build(app, tmp_path / "spa")
    db = app.state.db
    with TestClient(app) as client:
        api = AdminApi(client)
        page_path = f"/repos/{repo['id']}/limits"
        page = client.get(page_path)
        assert page.status_code == 200 and spa_build.INDEX_MARKER in page.text
        shown = api.get(page_path).json()["limits"]
        assert shown["server"]["enforced"] is True and shown["server"]["ram_budget_mb"] == 6144
        assert shown["order"] == ["request", "workflow", "repo", "default"]

        r = api.send("PUT", page_path, {"ram_mb": 2048, "cpus": 2})
        assert r.status_code == 200, r.text
        assert (r.json()["limits"]["default_ram_mb"], r.json()["limits"]["default_cpus"]) == (2048, 2.0)
        r = api.send(
            "PUT", page_path, {"workflow": ".github/workflows/ci.yml", "ram_mb": 3072, "cpus": None}
        )
        assert r.status_code == 200, r.text
        assert db.get_workflow_resource_limit(repo["id"], ".github/workflows/ci.yml")["ram_mb"] == 3072

        # Over the budget: a clear error and nothing changes.
        r = api.send("PUT", page_path, {"ram_mb": 9000})
        assert r.status_code == 422 and "run RAM budget of 6144 MB" in r.json()["detail"]
        r = api.send("PUT", page_path, {"cpus": "nan"})
        assert r.status_code == 422
        assert db.get_repo_by_id(repo["id"])["default_ram_mb"] == 2048
        assert api.send("PUT", page_path, {"ram_mb": 1024}, csrf=False).status_code == 403
        assert db.get_repo_by_id(repo["id"])["default_ram_mb"] == 2048

        # Saving other repository settings keeps the limits.
        r = api.send("PUT", f"/repos/{repo['id']}", {"timeout_seconds": 900})
        assert r.status_code == 200, r.text
        assert (r.json()["default_ram_mb"], r.json()["default_cpus"]) == (2048, 2.0)
        row = db.get_repo_by_id(repo["id"])
        assert row["timeout_seconds"] == 900
        assert row["default_ram_mb"] == 2048 and row["default_cpus"] == 2.0
        assert db.get_workflow_resource_limit(repo["id"], ".github/workflows/ci.yml")["ram_mb"] == 3072

        # Saving limits keeps the other repository settings.
        assert api.send("PUT", page_path, {"ram_mb": 1024}).status_code == 200
        row = db.get_repo_by_id(repo["id"])
        assert row["timeout_seconds"] == 900
        assert app.state.secret_box.decrypt_dict(row["encrypted_secrets"]) == {"TOKEN": "keep-me"}
        assert row["default_ram_mb"] == 1024 and row["default_cpus"] is None

        # Clearing a workflow's limits.
        assert api.send("PUT", page_path, {"workflow": ".github/workflows/ci.yml"}).status_code == 200
        assert db.get_workflow_resource_limit(repo["id"], ".github/workflows/ci.yml") is None
        assert api.get(page_path).json()["limits"]["workflows"] == []

        # Bearer tokens can't use the admin page or its API.
        assert client.get(page_path, headers={"Authorization": "Bearer x"}).status_code in (401, 403)
        r = api.get(page_path, headers={"Authorization": "Bearer x"})
        assert r.status_code == 403 and r.json()["code"] == "bearer_rejected"


def test_limits_page_says_when_limits_are_not_enforced(tmp_path: Path) -> None:
    """The page's "Not enforced" text is checked in tests/browser/test_repos.py::test_limits_page."""
    app, repo, op, _ = _app(tmp_path, budgets=False)
    with TestClient(app) as client:
        shown = AdminApi(client).get(f"/repos/{repo['id']}/limits").json()["limits"]
        assert shown["server"]["enforced"] is False
        r = client.put("/api/v1/repos/app/limits", headers=_h(op), json={"ram_mb": 20000})
        assert r.status_code == 200
        assert r.json()["server"]["enforced"] is False

