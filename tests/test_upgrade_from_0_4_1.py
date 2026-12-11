"""The admin UI and APIs must work on a database made by the last release, 0.4.1 (ACT-50).

``upgrade_0_4_1.sql`` is a dump of a database the real 0.4.1 code (4cf534f, schema version 22)
filled with repositories, secrets, limits, schedules, runs in every status, logs, metrics, failed
tests, artifacts, tokens, activity, GitHub and Impact settings. ``make_upgrade_0_4_1_fixture.py``
rebuilds it. Each test opens it with the current code (migrations run), then uses every page URL,
every ``GET /admin/api`` endpoint (found from the app's routes, so new ones are covered), a few
changes, a password login and the old API tokens.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.db import Database
from act_ci.spa import SPA_PAGE_PATTERNS
from tests.upgrade_0_4_1_values import (
    BRANCH_SECRET,
    DEPLOY_SECRET,
    GH_READ_TOKEN,
    GH_STATUS_TOKEN,
    GIT_CREDENTIAL,
    MASTER_KEY,
    OPERATOR_TOKEN,
    REPO_CREDENTIAL,
    REVOKED_TOKEN,
    VIEWER_TOKEN,
    WEBHOOK_SECRET,
)
from tests.spa_build import INDEX_MARKER, serve_fake_build
from tests.test_schema_upgrade import _schema

FIXTURE = Path(__file__).with_name("upgrade_0_4_1.sql")
ORIGIN = "http://testserver"
PASSWORD = "upgrade-password-0-4-1"
ALL_STATUSES = {"queued", "running", "passed", "failed", "cancelled", "timed_out"}
# Values that must never appear in an admin page's data.
SECRET_VALUES = [
    DEPLOY_SECRET, BRANCH_SECRET, REPO_CREDENTIAL, GIT_CREDENTIAL, GH_READ_TOKEN,
    GH_STATUS_TOKEN, WEBHOOK_SECRET, OPERATOR_TOKEN, VIEWER_TOKEN, REVOKED_TOKEN,
]


def _open(tmp_path: Path, test_settings: Settings, **changes: Any) -> FastAPI:
    data_dir = tmp_path / "upgraded"
    data_dir.mkdir()
    conn = sqlite3.connect(str(data_dir / "act_ci.db"))
    try:
        conn.executescript(FIXTURE.read_text(encoding="utf-8"))
    finally:
        conn.close()
    settings = dataclasses.replace(
        test_settings, data_dir=data_dir, master_key_env=MASTER_KEY, csrf_secret_env=None,
        allow_local_repos=False, **changes,
    )
    app = create_app(settings)
    serve_fake_build(app, tmp_path / "spa")
    return app


def _ids(app: FastAPI) -> dict[str, Any]:
    with app.state.service.db.connection() as conn:
        runs = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM runs")}
        repos = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM repos")}
    failed = next(r for r in runs.values() if r["requested_ref"] == "feature/login")
    return {"runs": runs, "repos": repos, "failed": failed["id"], "web": repos["webapp"]}


def _admin_api_gets(app: FastAPI) -> list[str]:
    paths: set[str] = set()
    for item in app.routes:
        contexts = (
            [item] if isinstance(item, APIRoute)
            else list(item.effective_route_contexts()) if hasattr(item, "effective_route_contexts")
            else []
        )
        for ctx in contexts:
            if ctx.path.startswith("/admin/api/") and "GET" in (ctx.methods or ()):
                paths.add(ctx.path)
    return sorted(paths)


def _fill(path: str, ids: dict[str, Any], app: FastAPI) -> list[str]:
    """Every URL for a route pattern, with each fixture id its parameters can take."""
    urls = [path]
    for name, values in (
        ("run_id", list(ids["runs"])),
        ("repo_id", [str(i) for i in ids["repos"].values()]),
    ):
        urls = [u.replace("{" + name + "}", v) for u in urls for v in values] if (
            "{" + name + "}" in path
        ) else urls
    left = [u for u in urls if "{" in u]
    assert not left, f"Teach this test the parameters of {path}"
    if path.endswith("/runs/{run_id}/logs"):
        db = app.state.service.db
        out = []
        for url in urls:
            run_id = url.split("/")[4]
            steps = [{"job_id": s["job_id"], "step_id": s["step_id"], "cursor": None}
                     for s in db.list_run_steps(run_id)]
            if steps:  # queued runs have no steps yet
                out.append(f"{url}?steps={json.dumps(steps)}")
        return out
    return urls


def _session(client: TestClient) -> str:
    resp = client.get("/admin/api/session")
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def _send(client: TestClient, method: str, url: str, body: Any = None) -> Any:
    headers = {"Origin": ORIGIN, "X-CSRF-Token": _session(client)}
    resp = client.request(method, url, json=body, headers=headers)
    assert resp.status_code == 200, (method, url, resp.text)
    return resp.json()


def _no_secrets(text: str, where: str) -> None:
    for value in SECRET_VALUES:
        assert value not in text, (where, value)


def test_old_database_opens_at_the_current_schema(tmp_path: Path, test_settings: Settings) -> None:
    app = _open(tmp_path, test_settings)
    fresh = tmp_path / "fresh.db"
    Database(fresh)
    upgraded, new = _schema(tmp_path / "upgraded" / "act_ci.db"), _schema(fresh)
    assert 22 in upgraded["versions"]
    assert upgraded == new
    assert ALL_STATUSES <= {r["status"] for r in _ids(app)["runs"].values()}


def test_every_page_and_admin_api_read_works_on_old_data(
    tmp_path: Path, test_settings: Settings
) -> None:
    app = _open(tmp_path, test_settings)
    ids = _ids(app)
    with TestClient(app) as client:
        for pattern in SPA_PAGE_PATTERNS:
            for url in _fill(pattern, ids, app):
                resp = client.get(url, headers={"Accept": "text/html"})
                assert resp.status_code == 200, (url, resp.text[:200])
                assert INDEX_MARKER in resp.text, url

        bodies: dict[str, Any] = {}
        gets = _admin_api_gets(app)
        assert "/admin/api/runs/{run_id}/logs" in gets and "/admin/api/github" in gets
        for path in gets:
            for url in _fill(path, ids, app):
                resp = client.get(url)
                assert resp.status_code == 200, (url, resp.text[:300])
                _no_secrets(resp.text, url)
                if path.endswith("/log.txt"):
                    # "Open as text": the run's whole log, masked, as text.
                    assert resp.headers["content-type"] == "text/plain; charset=utf-8", url
                    bodies[url] = resp.text
                    continue
                assert resp.headers["content-type"].startswith("application/json"), url
                bodies[url] = resp.json()

    failed, web = ids["failed"], ids["web"]
    repos = {r["name"]: r for r in bodies["/admin/api/repos"]["repos"]}
    assert repos["webapp"]["secret_keys"] == ["API_TOKEN", "DEPLOY_KEY"]
    assert repos["webapp"]["default_branch_secret_keys"] == ["API_TOKEN"]
    assert (repos["webapp"]["max_active_runs"], repos["webapp"]["queue_priority"]) == (2, 5)
    assert repos["webapp"]["job_allowed_networks"] == ["10.20.0.0/16"]
    assert repos["private-lib"]["credential_type"] == "token"
    assert repos["private-lib"]["has_credential"] is True
    assert repos["private-lib"]["runner_build"] == "fallback"
    assert bodies["/admin/api/repos"]["git_connection"]["configured"] is True

    assert {r["status"] for r in bodies["/admin/api/runs"]["runs"]} == ALL_STATUSES
    detail = bodies[f"/admin/api/runs/{failed}"]
    assert detail["run"]["status"] == "failed"
    assert detail["run"]["resources"]["oom_killed"] is True
    assert detail["run"]["reruns"][0]["status"] == "passed"
    assert "test_login" in bodies[f"/admin/api/runs/{failed}/log.txt"]
    report = bodies[f"/admin/api/runs/{failed}/report"]
    assert [t["name"] for t in report["failures"]["failed_tests"]] == ["test_login"]
    assert report["artifacts"]["total_bytes"] == 2168

    logs = next(v for k, v in bodies.items() if k.startswith(f"/admin/api/runs/{failed}/logs"))
    texts = {s["step_id"]: s["text"] for s in logs["steps"]}
    assert "Deploying with key ***" in texts["2"]
    running = next(r for r in ids["runs"].values() if r["status"] == "running")
    running_logs = next(
        v for k, v in bodies.items() if k.startswith(f"/admin/api/runs/{running['id']}/logs")
    )
    assert running_logs["steps"][0]["text"].startswith("token=***")

    tokens = {t["name"]: t for t in bodies["/admin/api/tokens"]["tokens"]}
    assert tokens["old-laptop"]["revoked_at"] and not tokens["ci-bot"]["revoked_at"]
    assert (tokens["ci-bot"]["max_active_runs"], tokens["ci-bot"]["queue_priority"]) == (3, -2)
    activity = bodies["/admin/api/activity"]
    assert {"runs.trigger", "repos.list"} <= {e["action"] for e in activity["entries"]}
    assert activity["counts"]["blocked"] >= 1

    github = bodies["/admin/api/github"]
    assert github["settings"]["has_read_token"] and github["settings"]["has_webhook_secret"]
    assert [c["pr_number"] for c in github["waiting"]] == [8]
    assert {"approved", "superseded", "closed"} <= {c["state"] for c in github["recent"]}
    impact = bodies["/admin/api/impact"]
    assert (impact["cost"]["rate_per_minute"], impact["cost"]["repo_ids"]) == (0.008, [web])
    assert bodies["/admin/api/backup"]["key_from_env"] is True

    schedules = bodies[f"/admin/api/repos/{web}/schedules"]["schedules"]
    assert [(s["cron"], s["enabled"]) for s in schedules] == [("0 3 * * *", True)]
    limits = bodies[f"/admin/api/repos/{web}/limits"]["limits"]
    assert (limits["default_ram_mb"], limits["default_cpus"]) == (2048, 1.5)
    assert [(w["workflow"], w["ram_mb"]) for w in limits["workflows"]] == [
        (".github/workflows/e2e.yml", 4096)
    ]


def test_changes_work_on_old_data(tmp_path: Path, test_settings: Settings) -> None:
    app = _open(tmp_path, test_settings, artifacts_max_mb=100)
    ids = _ids(app)
    web, failed = ids["web"], ids["failed"]
    svc = app.state.service
    with TestClient(app) as client:
        started = _send(client, "POST", "/admin/api/runs", {"repo": "webapp", "ref": "main"})
        assert started["run"]["status"] == "queued"
        assert _send(client, "POST", f"/admin/api/repos/{web}/run")["run_id"]

        edited = _send(client, "PUT", f"/admin/api/repos/{web}", {"timeout_seconds": 900})
        assert edited["timeout_seconds"] == 900
        assert edited["secret_keys"] == ["API_TOKEN", "DEPLOY_KEY"]
        assert edited["default_branch_secret_keys"] == ["API_TOKEN"]
        row = svc.db.get_repo_by_id(web)
        assert svc.secret_box.decrypt_dict(row["encrypted_secrets"]) == {
            "API_TOKEN": BRANCH_SECRET, "DEPLOY_KEY": DEPLOY_SECRET,
        }

        saved = _send(client, "PUT", f"/admin/api/repos/{web}/schedules/1",
                      {"cron": "15 4 * * 1", "ref": "main", "enabled": False})
        assert (saved["cron"], saved["enabled"]) == ("15 4 * * 1", False)

        bearer = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
        assert client.get("/api/v1/repos", headers=bearer).status_code == 200
        tokens = {t["name"]: t["id"] for t in client.get("/admin/api/tokens").json()["tokens"]}
        revoked = _send(client, "POST", f"/admin/api/tokens/{tokens['ci-bot']}/revoke")
        assert revoked["revoked_at"]
        assert client.get("/api/v1/repos", headers=bearer).status_code == 401

        # One kept artifact file is back in the data folder, the other is missing.
        with svc.db.connection() as conn:
            files = {r["path"]: dict(r) for r in conn.execute(
                "SELECT * FROM run_artifacts WHERE run_id = ?", (failed,))}
        kept = files["junit.xml"]
        folder = app.state.service.settings.artifacts_dir / failed
        folder.mkdir(parents=True)
        (folder / kept["stored_name"]).write_bytes(b"<testsuite/>")
        listed = client.get(f"/admin/api/runs/{failed}/report").json()["artifacts"]
        assert [f["path"] for f in listed["files"]] == ["junit.xml"]
        got = client.get(f"/runs/{failed}/artifacts/{kept['id']}")
        assert (got.status_code, got.content) == (200, b"<testsuite/>")
        gone = client.get(f"/runs/{failed}/artifacts/{files['login.png']['id']}")
        assert gone.status_code == 404
        assert "Artifact file not found" in gone.text


def test_password_login_and_old_tokens_work(tmp_path: Path, test_settings: Settings) -> None:
    app = _open(tmp_path, test_settings, admin_password_env=PASSWORD)
    failed = _ids(app)["failed"]
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/admin/api/repos").status_code == 401
        assert client.get("/runs").status_code == 303
        page = client.get("/login").text
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        resp = client.post("/login", data={"csrf_token": token, "password": PASSWORD})
        assert resp.status_code == 303
        assert client.get("/admin/api/repos").status_code == 200
        assert INDEX_MARKER in client.get(f"/runs/{failed}").text

    with TestClient(app) as api:
        viewer = {"Authorization": f"Bearer {VIEWER_TOKEN}"}
        runs = api.get("/api/v1/runs", headers=viewer)
        assert runs.status_code == 200 and len(runs.json()) >= 9
        logs = api.get(f"/api/v1/runs/{failed}/logs", headers=viewer)
        assert logs.status_code == 200
        assert DEPLOY_SECRET not in logs.text and "Deploying with key ***" in logs.text
        failures = api.get(f"/api/v1/runs/{failed}/failures", headers=viewer).json()
        assert [t["name"] for t in failures["failed_tests"]] == ["test_login"]
        revoked = api.get("/api/v1/repos", headers={"Authorization": f"Bearer {REVOKED_TOKEN}"})
        assert revoked.status_code == 401
