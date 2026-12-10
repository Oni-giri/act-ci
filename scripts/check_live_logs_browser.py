#!/usr/bin/env python3
"""Check the run page's live log updates in headless Chromium (ACT-43, React run page).

Starts Act-CI in this process (no worker, no Docker) with the React build, opens a running run's
page, writes log output the way the runner does, and checks that the page:
- polls /admin/api (run details, then only new log text), never /runs/{id}/live;
- shows exactly a full masked read of every step (short steps from the page, long ones through
  Copy log), and in Plain output;
- keeps steps the user closed, and text the user selected, while appending (a step that starts
  again, because its masked text changed, is replaced);
- shows exactly the masked text (a leading newline, CR and CRLF survive);
- loads finished steps again when a secret is added mid-run (the masker tag changes);
- reads no log text while nothing changes;
- after the run ends, loads late output once more, hides Stop run and stops polling;
- doesn't hammer the server when signed out, when the run is gone (404) or access is refused
  (403), and keeps retrying, slowly, on other errors.

Needs Python Playwright with Chromium and a React build (``frontend/dist``, or the package's):

    unset DOCKER_HOST
    PYTHONPATH=src:. python scripts/check_live_logs_browser.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import sync_playwright  # noqa: E402

from act_ci.app import create_app  # noqa: E402
from act_ci.ui_routes import ADMIN_PRINCIPAL  # noqa: E402
from scripts.ui_bench.server import BenchServer, bench_settings, find_build, serve_build  # noqa: E402

SECRET = "supersecretvalue"
LATER = "added-after-start"
CR_LOG = "\nfirst line\r\nsecond\rthird\n"


def _wait(predicate: Any, what: str, timeout: float = 15.0, page: Any = None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        # Not time.sleep() with a page: Playwright only handles events while it waits itself.
        if page is not None:
            page.wait_for_timeout(100)
        else:
            time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for {what}")


# (what, the answer /admin/api gives, the most requests allowed in 6 s)
STOPS = [
    ("signed out", {"status": 401, "json": {"detail": "Sign in", "code": "login_required"}}, 3),
    ("the run was deleted", {"status": 404, "json": {"detail": "Not Found", "code": "not_found"}}, 4),
    ("access refused", {"status": 403, "json": {"detail": "Not from here.", "code": "access_refused"}}, 3),
]


def _api_calls(page: Any, answer: dict[str, Any] | None) -> list[str]:
    """Answer every /admin/api request but the session with ``answer`` (or a 500), and list them."""
    calls: list[str] = []

    def handle(route: Any) -> None:
        if urlparse(route.request.url).path in ("/admin/api/session", "/admin/api/shell"):
            route.continue_()
            return
        calls.append(route.request.url)
        reply = answer or {"status": 500, "json": {"detail": "Boom", "code": "internal_error"}}
        route.fulfill(status=reply["status"], json=reply["json"])

    page.route("**/admin/api/**", handle)
    return calls


def check_stop(context: Any, url: str, name: str, answer: dict[str, Any], most: int) -> None:
    page = context.new_page()
    calls = _api_calls(page, answer)
    page.goto(url)
    page.wait_for_timeout(6000)
    assert 1 <= len(calls) <= most, (name, len(calls), calls)
    page.close()
    print(f"  {name}: {len(calls)} request(s) in 6 s")


def check_backoff(context: Any, url: str) -> None:
    """Other errors: keep trying, but not in a tight loop."""
    page = context.new_page()
    calls = _api_calls(page, None)
    page.goto(url)
    page.wait_for_timeout(8000)
    assert 2 <= len(calls) <= 8, calls
    page.close()
    print(f"  500 errors: {len(calls)} request(s) in 8 s")


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        app = create_app(bench_settings(Path(td) / "data"))
        serve_build(app, find_build(None))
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

        def write(text: str, step: str = "s1", job: str = "build", status: str | None = "running") -> None:
            db.upsert_step_log(
                run_id, job_id=job, job_name=job.title(), step_id=step,
                step_name=f"Step {step}", status=status, append_text=text,
            )

        big = "".join(f"line {i:05d} {'z' * 60}\n" for i in range(20_000))  # about 1.4 MB
        write("setup done\n", step="s0", status="passed")
        write(f"a={LATER}\n", step="later", status="passed")
        write(CR_LOG, step="cr")
        write("a\0b\n", step="nul", status="passed")
        write(big, step="big")
        write("first line of s1\nsecond line\n")
        write("second step starts\n", step="s2")

        server = BenchServer(app)
        server.start()
        base = server.base_url
        requests: list[str] = []
        log_texts: list[tuple[float, int]] = []  # (when, characters of log text in the answer)
        errors: list[str] = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                context = browser.new_context(
                    viewport={"width": 1280, "height": 900}, permissions=["clipboard-read", "clipboard-write"]
                )
                page = context.new_page()
                page.on("request", lambda r: requests.append(r.url))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: errors.append(str(e)))

                def on_response(resp: Any) -> None:
                    path = urlparse(resp.url).path
                    if path.startswith("/admin/api/runs/") and path.endswith("/logs") and resp.ok:
                        chars = sum(len(s["text"]) for s in json.loads(resp.body())["steps"])
                        log_texts.append((time.monotonic(), chars))

                page.on("response", on_response)
                page.goto(f"{base}/runs/{run_id}")

                def step(step_id: str, job: str = "build") -> Any:
                    return page.locator(f'.act-step[data-job-id="{job}"][data-step-id="{step_id}"]')

                def is_open(step_id: str, job: str = "build") -> bool:
                    return step(step_id, job).locator(".act-step-btn").get_attribute("aria-expanded") == "true"

                def open_step(step_id: str, job: str = "build") -> None:
                    step(step_id, job).locator(".act-step-btn").wait_for()
                    if not is_open(step_id, job):
                        step(step_id, job).locator(".act-step-btn").click()

                def shown(step_id: str, job: str = "build") -> str | None:
                    """The step's text as the page has it, or None while it loads."""
                    body = step(step_id, job).locator(".act-step-body")
                    if body.count() == 0 or body.locator(".act-log-loading").count():
                        return None
                    if body.locator(".act-log-box").count():  # a long log: only visible lines
                        body.get_by_role("button", name="Copy log").click()
                        page.wait_for_timeout(50)
                        return page.evaluate("navigator.clipboard.readText()")
                    return page.evaluate(
                        "(el) => el.querySelector('pre').textContent", body.element_handle()
                    )

                def full(step_id: str, job: str = "build") -> str:
                    logs = svc.get_run_logs(ADMIN_PRINCIPAL, run_id)
                    for j in logs.jobs:
                        for s in j.steps:
                            if (s.job_id, s.step_id) == (job, step_id):
                                return s.log or "(no output)"
                    raise AssertionError("no such step")

                def same(step_id: str, job: str = "build") -> bool:
                    return shown(step_id, job) == full(step_id, job)

                for s in ("s0", "later", "cr", "nul", "big", "s1", "s2"):
                    open_step(s)
                # The page starts from exactly the masked text.
                _wait(lambda: shown("cr") == full("cr") == CR_LOG, "the CR step", page=page)
                _wait(lambda: same("big"), "the long step", page=page)

                # The user closes s0 and selects text at the start of s1.
                step("s0").locator(".act-step-btn").click()
                selected = page.evaluate(
                    """() => {
                      const pre = document.querySelector('.act-step[data-step-id="s1"] pre');
                      const node = pre.querySelector('span').firstChild;
                      const range = document.createRange();
                      range.setStart(node, 0);
                      range.setEnd(node, 10);
                      getSelection().removeAllRanges();
                      getSelection().addRange(range);
                      return getSelection().toString();
                    }"""
                )
                assert selected == "first line", selected

                # Plain appends keep the selection and the closed step.
                write("appended line\n")
                _wait(lambda: same("s1"), "an appended line", page=page)
                assert page.evaluate("() => getSelection().toString()") == selected, "selection lost"
                assert not is_open("s0"), "a step the user closed was opened"
                write("more\n", step="big")
                _wait(lambda: same("big"), "the long step growing", page=page)

                # A secret split across two writes (the step starts again: the masked text
                # changed), then more output and a new job.
                write(f"token={SECRET[:7]}")
                _wait(lambda: same("s1"), "the first half", page=page)
                write(f"{SECRET[7:]} done\n")
                _wait(lambda: same("s1"), "the second half", page=page)
                assert shown("s1").endswith("token=*** done\n"), shown("s1")[-40:]
                write("compiling\n", step="t1", job="test")
                _wait(lambda: step("t1", "test").count() == 1, "a new job's step", page=page)
                open_step("t1", "test")
                _wait(lambda: same("t1", "test"), "a new job's log", page=page)

                # A secret added mid-run: the finished step that shows it is loaded again.
                assert shown("later") == f"a={LATER}\n"
                svc.update_repo_admin(
                    repo["id"], name="app", git_url=repo["git_url"], credential_type="none",
                    secrets_updates={"LATER": LATER},
                )
                _wait(lambda: shown("later") == full("later") == "a=***\n", "the new secret", page=page)
                assert LATER not in page.content()

                # Output after a CR, and a step with NUL.
                write("more\r\n", step="cr")
                _wait(lambda: same("cr"), "output after a CR", page=page)
                _wait(lambda: same("nul"), "a step with NUL", page=page)

                # Nothing changes for a while: polls continue, but read no log text.
                page.wait_for_timeout(1500)
                quiet_from = time.monotonic()
                page.wait_for_timeout(4000)
                quiet = [chars for when, chars in log_texts if when >= quiet_from]
                assert sum(quiet) == 0, f"read log text while nothing changed: {quiet}"
                print(f"  idle: {len(quiet)} log poll(s) in 4 s, no log text read")

                # Plain output has every step.
                page.get_by_role("radio", name="Plain output").click()
                plain = page.get_by_role("region", name="Combined plain-text log")
                plain.get_by_role("button", name="Copy log").click()
                page.wait_for_timeout(50)
                combined = page.evaluate("navigator.clipboard.readText()")
                for s in ("s1", "s2", "cr", "big"):
                    assert full(s) in combined, s
                assert SECRET not in combined and LATER not in combined
                page.get_by_role("radio", name="Grouped steps").click()

                # Steps finish, late output arrives, then the run ends.
                write("s1 finished\n", status="passed")
                write("", step="s2", status="passed")
                write("", step="cr", status="passed")
                write("", step="big", status="passed")
                write("", step="t1", job="test", status="passed")
                with db.connection(write=True) as conn:
                    conn.execute(
                        "UPDATE runs SET status = 'passed', finished_at = ? WHERE id = ?",
                        ("2026-12-09T12:00:00Z", run_id),
                    )
                write("late output\n", step="s2", status="passed")
                _wait(
                    lambda: page.get_by_role("button", name="Stop run").count() == 0,
                    "the finished state", page=page,
                )
                _wait(lambda: (shown("s2") or "").endswith("late output\n"), "late output", page=page)
                open_step("s0")
                for job, s in (
                    ("build", "s0"), ("build", "s1"), ("build", "s2"), ("test", "t1"),
                    ("build", "later"), ("build", "cr"), ("build", "nul"), ("build", "big"),
                ):
                    _wait(lambda: same(s, job), f"{job}/{s} at the end", page=page)
                assert SECRET not in page.content()

                page.wait_for_timeout(1000)
                count = len(requests)
                page.wait_for_timeout(4000)
                assert len(requests) == count, "still polling after the run ended"
                page.close()

                stop_context = browser.new_context()
                for name, answer, most in STOPS:
                    check_stop(stop_context, f"{base}/runs/{other_run_id}", name, answer, most)
                check_backoff(stop_context, f"{base}/runs/{other_run_id}")
                browser.close()
        finally:
            server.stop()

        api = [u for u in requests if "/admin/api/" in u]
        assert not [u for u in requests if urlparse(u).path.endswith("/live")], "polled /live"
        assert any(urlparse(u).path == f"/admin/api/runs/{run_id}" for u in api)
        assert any("steps" in parse_qs(urlparse(u).query) for u in api)
        assert not errors, errors
        print(f"OK: {len(api)} /admin/api requests, no console errors")


if __name__ == "__main__":
    main()
