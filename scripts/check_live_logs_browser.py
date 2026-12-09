#!/usr/bin/env python3
"""Check the run page's live log updates in headless Chromium (ACT-43).

Starts Act-CI in this process (no worker, no Docker), opens a running run's page, writes log
output the way the runner does, and checks that the page:
- polls /admin/api (run details, then only new log text), never /runs/{id}/live;
- shows exactly a full masked read of every step, in steps and in Plain output;
- keeps steps the user closed, and text the user selected, while appending (a step that starts
  again, because its masked text changed, is replaced, as before);
- after the run ends, loads late output once more, hides the Stop bar and stops polling.

Needs Python Playwright with Chromium: python scripts/check_live_logs_browser.py
"""

from __future__ import annotations

import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import uvicorn
from playwright.sync_api import sync_playwright

from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.ui_routes import ADMIN_PRINCIPAL

SECRET = "supersecretvalue"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait(predicate: Any, what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for {what}")


def main() -> None:
    port = _free_port()
    with tempfile.TemporaryDirectory() as td:
        settings = Settings(
            data_dir=Path(td) / "data",
            host="127.0.0.1",
            port=port,
            docker_host="unix:///nonexistent/docker.sock",
            act_binary="act",
            git_binary="git",
            docker_binary="docker",
            master_key_env="browser-check-master-key-0123456789abcdef",
            csrf_secret_env="browser-check-csrf-secret-0123456789abcdef",
            allow_local_repos=True,
            prune_interval_seconds=0,
            prune_until="168h",
            enable_worker=False,
        )
        app = create_app(settings)
        svc = app.state.service
        db = svc.db
        svc.create_repo_admin(
            name="app", git_url="https://github.com/example/app.git",
            secrets_dict={"ONE": SECRET},
        )
        repo = db.get_repo_by_name("app")
        run_id = db.create_run(
            repo_id=repo["id"], repo_name="app", requested_ref="main", workflow_path=None,
            event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
            encrypted_payload="", callback_url=None, triggered_by="admin-ui",
        )["id"]
        with db.connection(write=True) as conn:
            conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (run_id,))

        def write(text: str, step: str = "s1", job: str = "build", status: str | None = None) -> None:
            db.upsert_step_log(
                run_id, job_id=job, job_name=job.title(), step_id=step,
                step_name=f"Step {step}", status=status, append_text=text,
            )

        big = "".join(f"line {i:05d} {'z' * 60}\n" for i in range(20_000))  # about 1.4 MB
        write("setup done\n", step="s0", status="passed")
        write(big)
        write("second step starts\n", step="s2")

        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        _wait(lambda: server.started, "the server")

        requests: list[str] = []
        errors: list[str] = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                page.on("request", lambda r: requests.append(r.url))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(f"http://127.0.0.1:{port}/runs/{run_id}")

                def pre_text(step: str, job: str = "build") -> str:
                    return page.evaluate(
                        """([job, step]) => {
                          const d = document.querySelector(
                            `details[data-job-id="${job}"][data-step-id="${step}"]`);
                          return d ? d.querySelector("pre[data-step-log]").textContent : null;
                        }""",
                        [job, step],
                    )

                def full(step: str, job: str = "build") -> str:
                    logs = svc.get_run_logs(ADMIN_PRINCIPAL, run_id)
                    for j in logs.jobs:
                        for s in j.steps:
                            if (s.job_id, s.step_id) == (job, step):
                                return s.log or "(no output)"
                    raise AssertionError("no such step")

                # The user closes s0 and selects text at the start of s1.
                page.evaluate(
                    """() => {
                      const d = document.querySelector('details[data-step-id="s0"]');
                      d.dispatchEvent(new PointerEvent("pointerdown", {bubbles: true}));
                      d.open = false;
                      const pre = document.querySelector('details[data-step-id="s1"] pre');
                      const range = document.createRange();
                      range.setStart(pre.firstChild, 0);
                      range.setEnd(pre.firstChild, 10);
                      getSelection().removeAllRanges();
                      getSelection().addRange(range);
                    }"""
                )

                # Plain appends keep the selection and the closed step.
                write("appended line\n")
                _wait(lambda: pre_text("s1") == full("s1"), "an appended line")
                selection = page.evaluate("() => getSelection().toString()")
                assert selection == big[:10], f"selection lost: {selection!r}"
                assert page.evaluate(
                    "() => document.querySelector('details[data-step-id=\"s0\"]').open"
                ) is False, "a step the user closed was opened"

                # A secret split across two writes (the step starts again: the masked text
                # changed), then more output and a new job.
                write(f"token={SECRET[:7]}")
                _wait(lambda: pre_text("s1") == full("s1"), "the first half")
                write(f"{SECRET[7:]} done\n")
                _wait(lambda: pre_text("s1") == full("s1"), "the second half")
                assert pre_text("s1").endswith("token=*** done\n"), pre_text("s1")[-40:]
                write("compiling\n", step="t1", job="test")
                _wait(lambda: pre_text("t1", "test") == full("t1", "test"), "a new job's step")

                # Plain output matches the combined log.
                page.click("#seg-raw-btn")
                raw = svc.get_run_logs(ADMIN_PRINCIPAL, run_id).raw_log
                _wait(
                    lambda: page.evaluate("() => document.getElementById('raw-log-pre').textContent")
                    == raw,
                    "Plain output",
                )
                page.click("#seg-steps-btn")

                # Steps finish, late output arrives, then the run ends.
                write("s1 finished\n", status="passed")
                write("", step="s2", status="passed")
                write("", step="t1", job="test", status="passed")
                with db.connection(write=True) as conn:
                    conn.execute(
                        "UPDATE runs SET status = 'passed', finished_at = ? WHERE id = ?",
                        ("2026-12-09T12:00:00Z", run_id),
                    )
                write("late output\n", step="s2")
                _wait(
                    lambda: page.evaluate(
                        "() => document.getElementById('cancel-bar-wrap').style.display"
                    ) == "none",
                    "the finished state",
                )
                for job, step in (("build", "s0"), ("build", "s1"), ("build", "s2"), ("test", "t1")):
                    assert pre_text(step, job) == full(step, job), (job, step)
                assert pre_text("s2").endswith("late output\n")
                assert SECRET not in page.content()

                count = len(requests)
                time.sleep(4)
                assert len(requests) == count, "still polling after the run ended"
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)

        api = [u for u in requests if "/admin/api/" in u]
        assert not [u for u in requests if u.endswith("/live")], "polled /live"
        assert any(u.endswith(f"/admin/api/runs/{run_id}") for u in api)
        assert any("/logs?steps=" in u for u in api)
        assert not errors, errors
        print(f"OK: {len(api)} /admin/api requests, no console errors")


if __name__ == "__main__":
    main()
