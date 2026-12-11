"""Level 1 tests for live updates on the run page (ACT-14).

The React app renders the run page (no HTML from the server). These tests check what it polls:
run details (``/admin/api/runs/{id}``) and new log text (``/admin/api/runs/{id}/logs``), with
hostile text sent as JSON data, never as markup. In-place updates and the user's open/closed
choices are checked in a real browser (tests/browser/test_runs.py) and by frontend tests
(frontend/src/lib/logMerge.test.ts, runLogs.test.ts); structure.test.ts forbids
``dangerouslySetInnerHTML``, so logs and names are always written as text.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from act_ci.models import Principal, TriggerRunRequest

HOSTILE_LOG = "<script>alert('x')</script> & <b>bold</b>\n"


def _running_run_with_steps(app) -> str:
    svc = app.state.service
    db = app.state.db
    svc.create_repo_admin(
        name="live-app",
        git_url="https://github.com/example/live-app.git",
        credential_type="none",
    )
    principal = Principal(role="operator", token_id=1, token_name="op", source="api")
    run = svc.trigger_run(principal, TriggerRunRequest(repo="live-app", ref="main"))
    assert db.claim_next_queued_run() is not None
    db.upsert_step_log(
        run.id,
        job_id="build",
        job_name="Build",
        step_id="1",
        step_name="Install",
        status="passed",
        exit_code=0,
        append_text="installed\n",
    )
    db.upsert_step_log(
        run.id,
        job_id="build",
        job_name="Build",
        step_id="2",
        step_name="Test <&>",
        append_text=HOSTILE_LOG,
    )
    return run.id


def _logs(client: TestClient, run_id: str, step_ids: list[str]) -> dict:
    steps = [{"job_id": "build", "step_id": sid, "cursor": None} for sid in step_ids]
    resp = client.get(f"/admin/api/runs/{run_id}/logs", params={"steps": json.dumps(steps)})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/json"
    assert resp.headers["x-content-type-options"] == "nosniff"
    return resp.json()


def test_run_data_has_ids_for_in_place_updates_and_hostile_text_only_as_data(
    client: TestClient, app_instance
) -> None:
    run_id = _running_run_with_steps(app_instance)
    resp = client.get(f"/admin/api/runs/{run_id}")
    assert resp.headers["content-type"] == "application/json"
    assert resp.headers["x-content-type-options"] == "nosniff"
    data = resp.json()
    job = data["jobs"][0]
    assert (job["job_id"], job["job_name"], job["status"]) == ("build", "Build", "running")
    assert [(s["job_id"], s["step_id"], s["status"], s["step_name"]) for s in job["steps"]] == [
        ("build", "1", "passed", "Install"),
        ("build", "2", "running", "Test <&>"),
    ]
    # Logs come as JSON strings, exactly as written; the page itself holds none of it.
    logs = _logs(client, run_id, ["1", "2"])
    assert [s["text"] for s in logs["steps"]] == ["installed\n", HOSTILE_LOG]
    page = client.get(f"/runs/{run_id}")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    for text in ("alert(", "<b>bold</b>", "Test <&>", "Test &lt;&amp;&gt;", "installed"):
        assert text not in page.text, text


def test_run_details_and_logs_give_the_page_what_it_needs(
    client: TestClient, app_instance
) -> None:
    run_id = _running_run_with_steps(app_instance)
    data = client.get(f"/admin/api/runs/{run_id}").json()
    assert data["run"]["status"] == "running"
    steps = data["jobs"][0]["steps"]
    assert [(s["step_id"], s["status"]) for s in steps] == [("1", "passed"), ("2", "running")]
    assert data["jobs"][0]["job_id"] == "build"
    assert steps[1]["log_chars"] == len(HOSTILE_LOG)
    assert "log" not in steps[1]  # details read no logs
    assert isinstance(data["masker_tag"], str) and data["masker_tag"]
    update = _logs(client, run_id, ["2"])["steps"][0]
    assert (update["text"], update["complete"], update["log_chars"]) == (
        HOSTILE_LOG, True, len(HOSTILE_LOG),
    )
