"""Level 1 tests for live updates on the run page (ACT-14).

There is no browser or JavaScript engine in Level 1, so these tests check the server side (the
markup the script adopts and the JSON it polls) and the structure of the script itself. The
in-place behaviour still needs checking in a real browser during an active run.
"""

from __future__ import annotations

import re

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


def _page_script(html: str) -> str:
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    live = [s for s in scripts if "function renderLive" in s]
    assert len(live) == 1
    return live[0]


def test_run_page_marks_jobs_and_steps_for_in_place_updates(client: TestClient, app_instance) -> None:
    run_id = _running_run_with_steps(app_instance)
    html = client.get(f"/runs/{run_id}").text

    assert '<section class="om-card" data-job-id="build">' in html
    assert 'data-job-id="build" data-step-id="1" data-status="passed"' in html
    assert 'data-job-id="build" data-step-id="2" data-status="running"' in html
    for cls in ("js-job-name", "js-job-status", "js-job-steps", "js-step-icon", "js-step-name",
                "js-step-status", "<pre data-step-log"):
        assert cls in html
    # Logs and names are rendered as text.
    assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt; &amp; &lt;b&gt;bold&lt;/b&gt;" in html
    assert "<script>alert('x')</script>" not in html
    assert "Test &lt;&amp;&gt;" in html


def test_live_json_gives_the_script_what_it_needs(client: TestClient, app_instance) -> None:
    run_id = _running_run_with_steps(app_instance)
    data = client.get(f"/runs/{run_id}/live").json()
    assert data["run"]["status"] == "running"
    steps = data["jobs"][0]["steps"]
    assert [(s["step_id"], s["status"]) for s in steps] == [("1", "passed"), ("2", "running")]
    assert data["jobs"][0]["job_id"] == "build"
    assert steps[1]["log"] == HOSTILE_LOG


def test_live_script_updates_in_place_and_writes_logs_as_text(
    client: TestClient, app_instance
) -> None:
    run_id = _running_run_with_steps(app_instance)
    script = _page_script(client.get(f"/runs/{run_id}").text)

    # No longer rebuilds the whole step list.
    assert "jobsHtml" not in script
    assert "container.innerHTML" not in script
    # Adopts the server-rendered steps and keeps one element per step.
    assert 'querySelectorAll("details[data-step-id]")' in script
    assert "stepEls.get(key)" in script
    # Steps the user touched keep their open/closed state.
    assert 'dataset.userSet = "1"' in script
    assert 's.details.dataset.userSet !== "1"' in script
    # Logs and the plain output are written with text APIs only.
    # Step logs get only new text (ACT-43): appended as a text node, or replaced as text.
    assert "s.log.appendChild(document.createTextNode(update.text))" in script
    assert 's.log.textContent = update.text || "(no output)"' in script
    assert 'setLogText(rawLogPre, chunks.join("\\n")' in script
    assert "document.createTextNode(text.slice(old.length))" in script
    assert "pre.textContent = text" in script
    for line in script.splitlines():
        if "innerHTML" in line:
            assert "log" not in line.lower(), line
