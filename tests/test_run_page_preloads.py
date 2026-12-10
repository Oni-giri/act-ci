"""Run details' first-load hints (ACT-51): for a run that has ended, index.html preloads the
report, the actions and the default-open steps' logs, with the exact URLs the app asks for."""

from __future__ import annotations

import json
import re
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from act_ci import admin_api, live_logs
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL


@pytest.fixture
def app(test_settings: Settings) -> FastAPI:
    app = create_app(test_settings)
    app.state.service.create_repo_admin(
        name="alpha", git_url="https://example.invalid/alpha.git", credential_type="none"
    )
    return app


class _Req:
    def __init__(self, app: FastAPI) -> None:
        self.app = app


def _run(app: FastAPI, steps: list[tuple[str, str, str]], status: str | None) -> str:
    run_id = app.state.service.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="alpha")).id
    for job_id, step_id, step_status in steps:
        app.state.db.upsert_step_log(run_id, job_id=job_id, job_name=job_id.upper(), step_id=step_id,
                                     step_name=f"Step {step_id}", status=step_status,
                                     append_text=f"{job_id}/{step_id}\n")
    if status is not None:
        app.state.db.finish_run(run_id, status=status, exit_code=0 if status == "passed" else 1)
    return run_id


def _client_logs_url(details: dict, run_id: str) -> str | None:
    """frontend/src/lib/runs.ts: openSteps (failed, running, each job's last), first 20, cursor
    null; JSON.stringify, then encodeURIComponent. Written from the TypeScript, on the API's
    JSON, so the provider's database walk is checked against what the app really sees."""
    shown = []
    for job in details["jobs"]:
        for i, step in enumerate(job["steps"]):
            if step["status"] in ("failed", "running") or i == len(job["steps"]) - 1:
                shown.append({"job_id": step["job_id"], "step_id": step["step_id"], "cursor": None})
    shown = shown[:20]
    if not shown:
        return None
    return f"/runs/{run_id}/logs?steps=" + admin_api._uri_component(json.dumps(shown, separators=(",", ":"), ensure_ascii=False))


def test_an_ended_run_preloads_report_actions_and_open_logs(app: FastAPI) -> None:
    run_id = _run(app, [
        ("build", "1", "passed"), ("build", "2", "failed"), ("build", "3", "skipped"),
        ("test", "1", "passed"), ("test", "2", "passed"),
        ("lint", "1", "passed"),
    ], "failed")
    with TestClient(app) as c:
        details = c.get(f"/admin/api/runs/{run_id}").json()
        urls = admin_api.run_page_preloads(_Req(app), {"runId": run_id})
        assert urls == [f"/runs/{run_id}/report", f"/runs/{run_id}/actions", _client_logs_url(details, run_id)]
        steps = json.loads(unquote(urls[2].split("?steps=", 1)[1]))
        assert steps == [
            {"job_id": "build", "step_id": "2", "cursor": None},
            {"job_id": "build", "step_id": "3", "cursor": None},
            {"job_id": "test", "step_id": "2", "cursor": None},
            {"job_id": "lint", "step_id": "1", "cursor": None},
        ]
        # Each URL is one the API answers.
        for url in urls:
            assert c.get(f"/admin/api{url}").status_code == 200, url


def test_ids_are_encoded_as_encodeURIComponent_does(app: FastAPI) -> None:
    run_id = _run(app, [("jöb/ x", "st&p \"1\"", "failed")], "failed")
    with TestClient(app) as c:
        details = c.get(f"/admin/api/runs/{run_id}").json()
        urls = admin_api.run_page_preloads(_Req(app), {"runId": run_id})
        assert urls[2] == _client_logs_url(details, run_id)
        assert "%C3%B6b%2F%20x" in urls[2] and "%5C%221%5C%22" in urls[2]
        assert c.get(f"/admin/api{urls[2]}").status_code == 200


def test_at_most_twenty_steps_in_the_page_order(app: FastAPI) -> None:
    steps = [(f"job{j:02}", "1", "failed") for j in range(25)]
    run_id = _run(app, steps, "failed")
    with TestClient(app) as c:
        details = c.get(f"/admin/api/runs/{run_id}").json()
    urls = admin_api.run_page_preloads(_Req(app), {"runId": run_id})
    assert urls[2] == _client_logs_url(details, run_id)
    assert len(json.loads(unquote(urls[2].split("?steps=", 1)[1]))) == live_logs.MAX_LOG_STEPS_PER_REQUEST == 20


def test_no_steps_no_logs_read(app: FastAPI) -> None:
    run_id = _run(app, [], "cancelled")
    assert admin_api.run_page_preloads(_Req(app), {"runId": run_id}) == [
        f"/runs/{run_id}/report", f"/runs/{run_id}/actions",
    ]


@pytest.mark.parametrize("status", live_logs.ACTIVE_RUN_STATUSES)
def test_an_active_run_gets_none(app: FastAPI, status: str) -> None:
    """Its steps, their status and the report's phase may change before the app asks."""
    run_id = _run(app, [("build", "1", "running")], None)
    with app.state.db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET status = ? WHERE id = ?", (status, run_id))
    assert app.state.db.get_run(run_id)["status"] == status
    assert admin_api.run_page_preloads(_Req(app), {"runId": run_id}) == []


def test_an_unknown_run_gets_none(app: FastAPI) -> None:
    assert admin_api.run_page_preloads(_Req(app), {"runId": "run_nope"}) == []
    assert admin_api.run_page_preloads(_Req(app), {}) == []


def test_the_app_registers_it_for_run_details(app: FastAPI) -> None:
    assert app.state.spa._preload_providers["/runs/:runId"] is admin_api.run_page_preloads
    # The build's preload map has that page (frontend/src/routePaths.ts).
    assert re.search(r'path: "runs/:runId"', open("frontend/src/routePaths.ts", encoding="utf-8").read())
