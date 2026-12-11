"""The Runs and Run details routes of ``/admin/api`` (ACT-47): the same data and actions as the
Jinja Runs and Run details pages, behind the same access and CSRF checks."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from act_ci import admin_api_runs
from act_ci.admin_api_runs_models import (
    AdminLogRetention,
    AdminLogsCleared,
    AdminRerunFailed,
    AdminRunActions,
    AdminRunCreated,
    AdminRunsList,
)
from act_ci.admin_api_models import AdminRun
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.models import QueueStatusView, TriggerRunRequest
from act_ci.runs_views import runs_list
from act_ci.admin_auth import CSRF_HEADER
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.test_rerun_failed import MAIN, _app as _rerun_app, _fail, _pr_run

ORIGIN = "http://testserver"
PASSWORD = "correct-horse-battery"


@pytest.fixture
def app(test_settings: Settings) -> FastAPI:
    app = create_app(test_settings)
    for name in ("alpha", "beta"):
        app.state.service.create_repo_admin(
            name=name, git_url=f"https://example.invalid/{name}.git", credential_type="none"
        )
    return app


@pytest.fixture
def api(app: FastAPI) -> TestClient:
    with TestClient(app) as c:
        yield c


def _token(c: TestClient) -> str:
    return c.get("/admin/api/session").json()["csrf_token"]


def _send(c: TestClient, method: str, url: str, body: Any = None, token: str | None = "auto") -> httpx.Response:
    headers = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
    if token == "auto":
        token = _token(c)
    if token is not None:
        headers[CSRF_HEADER] = token
    return c.request(method, url, json=body, headers=headers)


def _trigger(app: FastAPI, repo: str = "alpha", **kw: Any) -> str:
    return app.state.service.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo, **kw)).id


def _finish(app: FastAPI, run_id: str, status: str, *, failed_job: str | None = None) -> None:
    db = app.state.db
    if failed_job:
        db.upsert_step_log(run_id, job_id=failed_job, job_name=failed_job, step_id="s1",
                           step_name="Test", status="failed", append_text="boom\n")
    db.finish_run(run_id, status=status, exit_code=0 if status == "passed" else 1)


def _routes() -> list[tuple[str, str]]:
    out = []
    for route in admin_api_runs.router.routes:
        assert isinstance(route, APIRoute)
        out += [(m, route.path.replace("{run_id}", "run_x")) for m in route.methods]
    return out


def test_router_has_the_planned_routes() -> None:
    assert sorted(_routes()) == sorted([
        ("GET", "/admin/api/runs"), ("POST", "/admin/api/runs"),
        ("POST", "/admin/api/runs/run_x/cancel"), ("POST", "/admin/api/runs/run_x/run-again"),
        ("POST", "/admin/api/runs/run_x/rerun-failed"), ("GET", "/admin/api/runs/run_x/actions"),
        ("GET", "/admin/api/queue"), ("PUT", "/admin/api/queue/drain"),
        ("GET", "/admin/api/log-retention"), ("POST", "/admin/api/log-retention/clear"),
    ])


def test_signed_out_and_refused_clients_get_401_and_403_on_every_route(test_settings: Settings) -> None:
    app = create_app(dataclasses.replace(test_settings, admin_password_env=PASSWORD))
    c = TestClient(app, follow_redirects=False)
    for method, url in _routes():
        resp = c.request(method, url, json={"repo": "alpha"})
        assert (resp.status_code, resp.json()["code"]) == (401, "login_required"), (method, url)
        assert resp.headers["cache-control"] == "no-store"
    refused = TestClient(create_app(test_settings), base_url="http://act-ci.example")
    for method, url in _routes():
        resp = refused.request(method, url, json={"repo": "alpha"})
        assert (resp.status_code, resp.json()["code"]) == (403, "access_refused"), (method, url)


def test_changes_need_csrf_and_nothing_happens_without_it(api: TestClient, app: FastAPI) -> None:
    run_id = _trigger(app)
    for method, url, body in (
        ("POST", "/admin/api/runs", {"repo": "alpha"}),
        ("POST", f"/admin/api/runs/{run_id}/cancel", None),
        ("POST", f"/admin/api/runs/{run_id}/run-again", None),
        ("POST", f"/admin/api/runs/{run_id}/rerun-failed", None),
        ("PUT", "/admin/api/queue/drain", {"draining": True}),
        ("POST", "/admin/api/log-retention/clear", {"days": 30}),
    ):
        resp = _send(api, method, url, body, token=None)
        assert (resp.status_code, resp.json()["code"]) == (403, "csrf_invalid"), url
        evil = api.request(method, url, json=body, headers={
            "Origin": "https://evil.example", CSRF_HEADER: _token(api)})
        assert evil.json()["code"] == "origin_rejected", url
    assert len(app.state.db.list_runs(limit=10)) == 1
    assert app.state.db.get_run(run_id)["status"] == "queued"
    assert app.state.service.current_queue_status().draining is False


# ---- GET /runs ----


def _set_status(app: FastAPI, run_id: str, status: str) -> None:
    with app.state.db.connection() as conn:
        conn.execute("UPDATE runs SET status = ? WHERE id = ?", (status, run_id))


def test_runs_list_has_tabs_counts_needs_you_and_step_results(api: TestClient, app: FastAPI) -> None:
    failed = _trigger(app, ref="main")
    _finish(app, failed, "failed", failed_job="build")
    passed = _trigger(app, "beta", ref="main")
    _finish(app, passed, "passed")
    running = _trigger(app, ref="dev")
    _set_status(app, running, "running")
    queued = _trigger(app, ref="other")

    resp = api.get("/admin/api/runs")
    assert resp.status_code == 200
    data = AdminRunsList.model_validate(resp.json())
    assert [r.id for r in data.runs] == [queued, running, passed, failed]
    assert data.repos == ["alpha", "beta"]
    assert data.selected_repo == "" and data.selected_status == ""
    assert data.tab_total == 4
    assert data.tab_counts.model_dump() == {
        "queued": 1, "running": 1, "passed": 1, "failed": 1, "cancelled": 0, "timed_out": 0}
    assert (data.attention_count, data.attention_has_failed) == (1, True)
    assert data.step_summaries[failed].model_dump() == {"passed": 0, "failed": 1, "total": 1}
    assert data.queue.queued_runs == 1 and data.queue.draining is False

    needs = AdminRunsList.model_validate(api.get("/admin/api/runs?status=attention").json())
    assert [r.id for r in needs.runs] == [failed] and needs.selected_status == "attention"
    beta = AdminRunsList.model_validate(api.get("/admin/api/runs?repo=beta").json())
    assert [r.id for r in beta.runs] == [passed] and beta.tab_total == 1
    assert beta.attention_count == 0 and beta.selected_repo == "beta"
    only_failed = AdminRunsList.model_validate(api.get("/admin/api/runs?status=failed&repo=alpha").json())
    assert [r.id for r in only_failed.runs] == [failed]
    # An unknown status is dropped, as on the Jinja page; an unknown repo matches nothing.
    bogus = AdminRunsList.model_validate(api.get("/admin/api/runs?status=bogus&repo=nope").json())
    assert bogus.selected_status == "" and bogus.selected_repo == "nope" and bogus.runs == []
    # The queued run carries its wait reason.
    queued_run = next(r for r in data.runs if r.id == queued)
    assert queued_run.wait_reason


def test_runs_list_matches_the_shared_view(api: TestClient, app: FastAPI) -> None:
    made = []
    for i in range(6):
        rid = _trigger(app, "alpha" if i % 2 else "beta", ref=f"r{i % 3}")
        _finish(app, rid, ("failed", "passed", "timed_out")[i % 3])
        made.append(rid)
    newest_first = [r["id"] for r in api.get("/admin/api/runs").json()["runs"]]
    assert newest_first == made[::-1]
    for repo, status in (("", ""), ("alpha", ""), ("", "attention"), ("beta", "failed")):
        expected = runs_list(app.state.service, ADMIN_PRINCIPAL, repo, status)
        got = api.get("/admin/api/runs", params={"repo": repo, "status": status}).json()
        assert [r["id"] for r in got["runs"]] == [r.id for r in expected.runs]
        assert got["attention_count"] == expected.attention_count
        assert got["tab_counts"] == expected.tab_counts


def _add_bare_runs(app: FastAPI, n: int, repo: str = "alpha", ref: str = "main",
                   status: str | None = None) -> list[str]:
    db = app.state.db
    row = db.get_repo_by_name(repo)
    made = []
    for _ in range(n):
        run_id = db.create_run(repo_id=row["id"], repo_name=repo, requested_ref=ref,
                               workflow_path=None, event_name=None, is_private=False,
                               has_overlay=False, has_replacement_workflow=False,
                               encrypted_payload="", callback_url=None, triggered_by="t")["id"]
        if status:
            _set_status(app, run_id, status)
        made.append(run_id)
    return made


def _pages(api: TestClient, **params: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Every page of a filter, following Older (the last run shown) until the last."""
    ids: list[str] = []
    pages = []
    cursor: dict[str, str] = {}
    while True:
        page = api.get("/admin/api/runs", params={**params, **cursor}).json()
        pages.append(page)
        ids += [r["id"] for r in page["runs"]]
        if not page["runs"] or page["offset"] + len(page["runs"]) >= page["total"]:
            return ids, pages
        cursor = {"before": page["runs"][-1]["id"]}
        assert len(pages) < 20, "Older never ends"


def test_runs_list_pages_reach_every_run_its_tab_counts(api: TestClient, app: FastAPI) -> None:
    made = _add_bare_runs(app, 230) + _add_bare_runs(app, 20, "beta", status="passed")
    first = api.get("/admin/api/runs").json()
    assert len(first["runs"]) == 100 and (first["offset"], first["limit"]) == (0, 100)
    # The tabs and the list count every run, not only the newest 200.
    assert first["tab_total"] == first["total"] == 250
    assert first["tab_counts"]["queued"] == 230 and first["tab_counts"]["passed"] == 20
    ids, pages = _pages(api)
    assert ids == made[::-1] and [len(p["runs"]) for p in pages] == [100, 100, 50]
    assert [p["offset"] for p in pages] == [0, 100, 200]
    # A status tab and a repo filter page the same way.
    queued, _ = _pages(api, status="queued")
    assert queued == made[:230][::-1]
    beta, beta_pages = _pages(api, repo="beta")
    assert beta == made[230:][::-1] and beta_pages[0]["total"] == beta_pages[0]["tab_total"] == 20
    # After the oldest run: nothing, the same counts.
    past = api.get("/admin/api/runs", params={"before": made[0]}).json()
    assert past["runs"] == [] and past["total"] == 250 and past["offset"] == 250
    # The shared view gives the same pages.
    view = runs_list(app.state.service, ADMIN_PRINCIPAL, None, None, before=pages[0]["runs"][-1]["id"])
    assert [r.id for r in view.runs] == [r["id"] for r in pages[1]["runs"]]


def test_an_older_page_keeps_its_runs_as_new_runs_come(api: TestClient, app: FastAPI) -> None:
    made = _add_bare_runs(app, 250)
    _, pages = _pages(api)
    second = pages[1]
    newer = _add_bare_runs(app, 7)
    again = api.get("/admin/api/runs", params={"before": pages[0]["runs"][-1]["id"]}).json()
    # The same runs, in the same order; only its position among them all moved.
    assert [r["id"] for r in again["runs"]] == [r["id"] for r in second["runs"]]
    assert (again["offset"], again["total"]) == (107, 257)
    assert newer and made


def test_newer_goes_back_a_page_and_the_first_page_from_near_the_top(api: TestClient, app: FastAPI) -> None:
    made = _add_bare_runs(app, 250)[::-1]  # newest first
    third = api.get("/admin/api/runs", params={"before": made[199]}).json()
    assert [r["id"] for r in third["runs"]] == made[200:]
    back = api.get("/admin/api/runs", params={"after": made[200]}).json()
    assert [r["id"] for r in back["runs"]] == made[100:200] and back["offset"] == 100
    # Fewer than a page newer: the first page.
    top = api.get("/admin/api/runs", params={"after": made[40]}).json()
    assert [r["id"] for r in top["runs"]] == made[:100] and top["offset"] == 0
    # A run that's gone: the first page.
    gone = api.get("/admin/api/runs", params={"before": "run_missing"}).json()
    assert [r["id"] for r in gone["runs"]] == made[:100] and gone["offset"] == 0


def test_needs_you_pages_and_matches_its_count(api: TestClient, app: FastAPI) -> None:
    # 120 failures on 120 refs: each needs you.
    made = [_add_bare_runs(app, 1, ref=f"r{i}", status="failed")[0] for i in range(120)]
    first = api.get("/admin/api/runs", params={"status": "attention"}).json()
    assert first["attention_count"] == first["total"] == 120 and len(first["runs"]) == 100
    ids, pages = _pages(api, status="attention")
    assert ids == made[::-1] and pages[1]["offset"] == 100
    back = api.get("/admin/api/runs", params={"status": "attention", "after": ids[100]}).json()
    assert [r["id"] for r in back["runs"]] == ids[:100]
    # The other tabs count Needs you the same way.
    assert api.get("/admin/api/runs").json()["attention_count"] == 120


def test_runs_list_refuses_a_long_cursor(api: TestClient) -> None:
    assert api.get("/admin/api/runs", params={"before": "r" * 200}).status_code == 422


def test_long_filters_are_refused_without_echoing_them(api: TestClient) -> None:
    resp = api.get("/admin/api/runs", params={"repo": "s3cret" * 100})
    assert resp.status_code == 422 and "s3cret" not in resp.text


# ---- POST /runs ----


def test_trigger_runs_a_workflow_with_every_field(api: TestClient, app: FastAPI) -> None:
    resp = _send(api, "POST", "/admin/api/runs", {
        "repo": " alpha ", "ref": " main ", "workflow": ".github/workflows/ci.yml", "event": "push",
        "job": "test", "private": True, "group": "pr-1", "ram_mb": 512, "cpus": 1.5,
    })
    assert resp.status_code == 200, resp.text
    created = AdminRunCreated.model_validate(resp.json())
    run = created.run
    assert (run.repo, run.ref, run.workflow, run.event, run.private, run.group, run.job) == (
        "alpha", "main", ".github/workflows/ci.yml", "push", True, "pr-1", "test")
    assert run.partial is True and created.merged_into_existing is False
    res = app.state.db.get_run_resources(run.id)
    assert (res["requested_ram_mb"], res["requested_cpus"], res["ram_limit_source"]) == (512, 1.5, "request")


def test_trigger_blanks_mean_unset(api: TestClient, app: FastAPI) -> None:
    run = _send(api, "POST", "/admin/api/runs", {
        "repo": "alpha", "ref": "  ", "workflow": " ", "event": "", "job": "", "group": "  "}).json()["run"]
    assert (run["ref"], run["workflow"], run["event"], run["job"], run["group"]) == ("HEAD", None, None, None, None)


@pytest.mark.parametrize("body", [
    {"repo": "alpha", "job": "bad job!"},
    {"repo": "alpha", "ram_mb": 1},
    {"repo": "alpha", "cpus": 0},
    {"repo": "   "},
    {"repo": "alpha", "private": "s3cret-value"},
])
def test_trigger_validation_never_echoes_what_was_sent(api: TestClient, app: FastAPI, body: dict) -> None:
    resp = _send(api, "POST", "/admin/api/runs", body)
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "invalid_request"
    for value in body.values():
        if isinstance(value, str) and value.strip() and value != "alpha":
            assert value not in resp.text
    assert app.state.db.list_runs(limit=5) == []


def test_trigger_unknown_repo_is_404(api: TestClient) -> None:
    resp = _send(api, "POST", "/admin/api/runs", {"repo": "nope"})
    assert (resp.status_code, resp.json()["code"]) == (404, "not_found")


# ---- Stop, Run again, Rerun failed jobs, actions ----


def test_cancel_stops_a_queued_run(api: TestClient, app: FastAPI) -> None:
    run_id = _trigger(app)
    resp = _send(api, "POST", f"/admin/api/runs/{run_id}/cancel")
    assert resp.status_code == 200
    assert AdminRun.model_validate(resp.json()).status == "cancelled"
    assert app.state.db.get_run(run_id)["status"] == "cancelled"
    assert _send(api, "POST", "/admin/api/runs/run_nope/cancel").status_code == 404


def test_run_again_never_reuses_and_keeps_the_settings(api: TestClient, app: FastAPI) -> None:
    run_id = _trigger(app, ref="main", private=True, group="g1")
    _finish(app, run_id, "passed")
    resp = _send(api, "POST", f"/admin/api/runs/{run_id}/run-again")
    assert resp.status_code == 200, resp.text
    again = AdminRun.model_validate(resp.json())
    assert again.id != run_id and again.private is True and again.group == "g1"
    assert app.state.db.get_run(again.id)["skip_reuse"] in (1, True)


def test_rerun_failed_and_actions(test_settings: Settings, tmp_path: Path) -> None:
    app = _rerun_app(tmp_path)
    c = TestClient(app)
    svc = app.state.service
    run_id = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main")).id
    # Active: nothing to rerun yet, and the button's refusal comes back as an error.
    actions = AdminRunActions.model_validate(c.get(f"/admin/api/runs/{run_id}/actions").json())
    assert actions == AdminRunActions(can_rerun_commit=True, rerun_jobs=[])
    refused = _send(c, "POST", f"/admin/api/runs/{run_id}/rerun-failed")
    assert refused.status_code == 422 and refused.json()["detail"]
    _fail(app, run_id, job="test")
    actions = AdminRunActions.model_validate(c.get(f"/admin/api/runs/{run_id}/actions").json())
    assert actions.rerun_jobs == ["test"]
    resp = _send(c, "POST", f"/admin/api/runs/{run_id}/rerun-failed")
    assert resp.status_code == 200, resp.text
    result = AdminRerunFailed.model_validate(resp.json())
    assert result.jobs == ["test"] and len(result.runs) == 1 and result.runs[0].partial
    assert c.get("/admin/api/runs/run_nope/actions").status_code == 404

    fork = _pr_run(app, fork=True, number=9, sha=MAIN)
    _fail(app, fork["id"])
    actions = AdminRunActions.model_validate(c.get(f"/admin/api/runs/{fork['id']}/actions").json())
    assert actions == AdminRunActions(can_rerun_commit=False, rerun_jobs=[])
    assert _send(c, "POST", f"/admin/api/runs/{fork['id']}/rerun-failed").status_code == 422
    assert _send(c, "POST", f"/admin/api/runs/{fork['id']}/run-again").status_code == 422


# ---- Queue and drain mode ----


def test_drain_mode_on_and_off(api: TestClient, app: FastAPI) -> None:
    _trigger(app)
    status = QueueStatusView.model_validate(api.get("/admin/api/queue").json())
    assert status.draining is False and status.queued_runs == 1
    on = QueueStatusView.model_validate(_send(api, "PUT", "/admin/api/queue/drain", {"draining": True}).json())
    assert on.draining is True and on.safe_to_restart is True and on.drain_started_at
    assert api.get("/admin/api/runs").json()["queue"]["draining"] is True
    off = QueueStatusView.model_validate(_send(api, "PUT", "/admin/api/queue/drain", {"draining": False}).json())
    assert off.draining is False
    assert _send(api, "PUT", "/admin/api/queue/drain", {"draining": "yes please"}).status_code == 422


# ---- Log retention ----


def test_log_retention_sizes_choices_and_clear(api: TestClient, app: FastAPI) -> None:
    run_id = _trigger(app)
    _finish(app, run_id, "failed", failed_job="build")
    with app.state.db.connection() as conn:
        conn.execute("UPDATE runs SET finished_at = '2020-01-01T00:00:00Z' WHERE id = ?", (run_id,))
    data = AdminLogRetention.model_validate(api.get("/admin/api/log-retention").json())
    assert data.default_days == 30 and data.total.runs == 1 and data.total.bytes > 0
    assert [c.days for c in data.choices] == [7, 30, 90, 180, 365]
    assert all(c.runs == 1 for c in data.choices)
    resp = _send(api, "POST", "/admin/api/log-retention/clear", {"days": 30})
    cleared = AdminLogsCleared.model_validate(resp.json())
    assert cleared.runs == 1 and cleared.message.startswith("Cleared logs from 1 run older than 30 days")
    again = AdminLogsCleared.model_validate(
        _send(api, "POST", "/admin/api/log-retention/clear", {"days": 30}).json())
    assert again.runs == 0 and again.message == "No logs older than 30 days to clear"
    assert _send(api, "POST", "/admin/api/log-retention/clear", {"days": 0}).status_code == 422
