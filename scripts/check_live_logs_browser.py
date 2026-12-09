#!/usr/bin/env python3
"""Check the run page's live log updates in headless Chromium (ACT-43).

Starts Act-CI in this process (no worker, no Docker), opens a running run's page, writes log
output the way the runner does, and checks that the page:
- polls /admin/api (run details, then only new log text), never /runs/{id}/live;
- shows exactly a full masked read of every step, in steps and in Plain output;
- keeps steps the user closed, and text the user selected, while appending (a step that starts
  again, because its masked text changed, is replaced, as before);
- starts from exactly the masked text (a leading newline, CR and CRLF survive the HTML parser);
- loads finished steps again when a secret is added mid-run (the masker tag changes);
- after the run ends, loads late output once more, hides the Stop bar and stops polling;
- stops polling with a short message when signed out again within a minute, when the run is
  gone (404) or access is refused (403), and backs off on other errors.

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
LATER = "added-after-start"
CR_LOG = "\nfirst line\r\nsecond\rthird\n"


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


# (what, the answer /admin/api gives, the start of the note the page shows)
STOPS = [
    ("signed out again within a minute", {"status": 401, "json": {"code": "login_required"}},
     "Live updates stopped: you're signed out"),
    ("the run was deleted", {"status": 404, "json": {"code": "not_found"}},
     "Live updates stopped: this run no longer exists"),
    ("access refused", {"status": 403, "json": {"detail": "Not from here.", "code": "access_refused"}},
     "Live updates stopped: access refused. Not from here."),
]


def _api_calls(page: Any, answer: dict[str, Any] | None) -> list[str]:
    """Answer every /admin/api request with ``answer`` (or a 500), and list them."""
    calls: list[str] = []

    def handle(route: Any) -> None:
        calls.append(route.request.url)
        reply = answer or {"status": 500, "json": {"code": "internal_error"}}
        route.fulfill(status=reply["status"], json=reply["json"])

    page.route("**/admin/api/**", handle)
    return calls


def check_stop(browser: Any, url: str, name: str, answer: dict[str, Any], note: str) -> None:
    page = browser.new_page()
    # A reload for the login happened just now: a 401 mustn't reload again.
    page.add_init_script("sessionStorage.setItem('act-ci-login-reload', String(Date.now()))")
    calls = _api_calls(page, answer)
    page.goto(url)
    _wait(lambda: page.locator("#live-note").is_visible(), f"the note ({name})")
    text = page.locator("#live-note").inner_text()
    assert text.startswith(note), (name, text)
    count = len(calls)
    # Not time.sleep(): Playwright only handles requests and events while it waits itself.
    page.wait_for_timeout(4000)
    assert len(calls) == count == 1, (name, calls)
    page.close()


def check_backoff(browser: Any, url: str) -> None:
    """Other errors: keep trying, waiting longer each time (1.5 s, then 3 s, then 6 s)."""
    page = browser.new_page()
    calls = _api_calls(page, None)
    page.goto(url)
    page.wait_for_timeout(8000)
    assert 2 <= len(calls) <= 3, calls
    assert not page.locator("#live-note").is_visible()
    page.close()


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
        def new_run() -> str:
            new_id = db.create_run(
                repo_id=repo["id"], repo_name="app", requested_ref="main", workflow_path=None,
                event_name=None, is_private=False, has_overlay=False,
                has_replacement_workflow=False, encrypted_payload="", callback_url=None,
                triggered_by="admin-ui",
            )["id"]
            with db.connection(write=True) as conn:
                conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (new_id,))
            return str(new_id)

        run_id = new_run()
        other_run_id = new_run()

        def write(text: str, step: str = "s1", job: str = "build", status: str | None = None) -> None:
            db.upsert_step_log(
                run_id, job_id=job, job_name=job.title(), step_id=step,
                step_name=f"Step {step}", status=status, append_text=text,
            )

        big = "".join(f"line {i:05d} {'z' * 60}\n" for i in range(20_000))  # about 1.4 MB
        write("setup done\n", step="s0", status="passed")
        write(f"a={LATER}\n", step="later", status="passed")
        write(CR_LOG, step="cr")
        write("a\0b\n", step="nul", status="passed")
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

                # The page starts from exactly the masked text, before any update.
                assert pre_text("cr") == full("cr") == CR_LOG, repr(pre_text("cr"))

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

                # A secret added mid-run: the finished step that shows it is loaded again.
                assert pre_text("later") == f"a={LATER}\n"
                svc.update_repo_admin(
                    repo["id"], name="app", git_url=repo["git_url"], credential_type="none",
                    secrets_updates={"LATER": LATER},
                )
                _wait(lambda: pre_text("later") == full("later") == "a=***\n", "the new secret")
                assert LATER not in page.content()

                # Output after a CR, and a step HTML can't hold (NUL) loaded by the page.
                write("more\r\n", step="cr")
                _wait(lambda: pre_text("cr") == full("cr"), "output after a CR")
                _wait(lambda: pre_text("nul") == full("nul"), "a step with NUL")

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
                for job, step in (
                    ("build", "s0"), ("build", "s1"), ("build", "s2"), ("test", "t1"),
                    ("build", "later"), ("build", "cr"), ("build", "nul"),
                ):
                    assert pre_text(step, job) == full(step, job), (job, step)
                assert pre_text("s2").endswith("late output\n")
                assert SECRET not in page.content()

                count = len(requests)
                # Not time.sleep(): Playwright only records requests while it waits itself.
                page.wait_for_timeout(4000)
                assert len(requests) == count, "still polling after the run ended"

                for name, answer, note in STOPS:
                    check_stop(browser, f"http://127.0.0.1:{port}/runs/{other_run_id}",
                               name, answer, note)
                check_backoff(browser, f"http://127.0.0.1:{port}/runs/{other_run_id}")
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
