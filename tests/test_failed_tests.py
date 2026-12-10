"""Failed test summaries from step logs and report files (ACT-35)."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from act_ci import failed_tests
from act_ci.failed_tests import (
    MAX_ERROR_CHARS,
    MAX_NAME_CHARS,
    MAX_TESTS,
    failure_excerpt,
    summarize_log,
    summarize_report,
)

# ---------------------------------------------------------------------------
# Sample output
# ---------------------------------------------------------------------------


def _go_event(action: str, test: str | None = None, output: str | None = None, **extra: Any) -> str:
    event: dict[str, Any] = {"Time": "2026-12-09T10:00:00Z", "Action": action, "Package": "example.com/calc"}
    if test:
        event["Test"] = test
    if output is not None:
        event["Output"] = output
    event.update(extra)
    return json.dumps(event)


GO_JSON_LOG = "\n".join(
    [
        "go: downloading example.com/dep v1.0.0",
        _go_event("start"),
        _go_event("run", "TestAdd"),
        _go_event("output", "TestAdd", "=== RUN   TestAdd\n"),
        _go_event("output", "TestAdd", "    calc_test.go:9: Add(1, 2) = 4, want 3\n"),
        _go_event("output", "TestAdd", "--- FAIL: TestAdd (0.00s)\n"),
        _go_event("fail", "TestAdd", Elapsed=0),
        _go_event("run", "TestDiv"),
        _go_event("run", "TestDiv/by_zero"),
        _go_event("output", "TestDiv/by_zero", "    calc_test.go:20: expected an error\n"),
        _go_event("fail", "TestDiv/by_zero", Elapsed=0),
        _go_event("fail", "TestDiv", Elapsed=0),
        _go_event("pass", "TestSub", Elapsed=0),
        _go_event("output", None, "FAIL\texample.com/calc\t0.003s\n"),
        _go_event("fail", None, Elapsed=0.003),
        json.dumps({"ImportPath": "example.com/broken [example.com/broken.test]", "Action": "build-output", "Output": "# example.com/broken\n"}),
        json.dumps({"ImportPath": "example.com/broken [example.com/broken.test]", "Action": "build-output", "Output": "broken/x_test.go:5:2: undefined: Foo\n"}),
        json.dumps({"ImportPath": "example.com/broken [example.com/broken.test]", "Action": "build-fail"}),
        json.dumps({"Action": "output", "Package": "example.com/broken", "Output": "FAIL\texample.com/broken [build failed]\n"}),
        json.dumps({"Action": "fail", "Package": "example.com/broken", "FailedBuild": "example.com/broken [example.com/broken.test]"}),
    ]
)

JUNIT_XML = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="1" failures="1" tests="3">
    <testcase classname="tests.test_calc" name="test_add" file="tests/test_calc.py" line="3" time="0.001">
      <failure message="assert 3 == 4">def test_add():
&gt;       assert add(1, 2) == 4
E       assert 3 == 4</failure>
    </testcase>
    <testcase classname="tests.test_calc" name="test_sub" time="0.001"/>
    <testcase classname="tests.test_db" name="test_connect" time="0.001">
      <error message="ConnectionError: refused" type="ConnectionError"/>
    </testcase>
    <testcase classname="tests.test_calc" name="test_skip"><skipped message="later"/></testcase>
  </testsuite>
</testsuites>
"""

PLAYWRIGHT_REPORT: dict[str, Any] = {
    "config": {"version": "1.49.0"},
    "suites": [
        {
            "title": "example.spec.ts",
            "file": "example.spec.ts",
            "specs": [
                {
                    "title": "has title",
                    "file": "example.spec.ts",
                    "line": 3,
                    "tests": [{"projectName": "chromium", "status": "expected", "results": [{"status": "passed"}]}],
                }
            ],
            "suites": [
                {
                    "title": "navigation",
                    "file": "example.spec.ts",
                    "specs": [
                        {
                            "title": "get started link",
                            "file": "example.spec.ts",
                            "line": 10,
                            "tests": [
                                {
                                    "projectName": "chromium",
                                    "status": "unexpected",
                                    "results": [
                                        {
                                            "status": "failed",
                                            "error": {"message": "\u001b[31mError: expect(locator).toBeVisible() failed\u001b[39m"},
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "title": "flaky one",
                            "file": "example.spec.ts",
                            "line": 20,
                            "tests": [{"projectName": "chromium", "status": "flaky", "results": []}],
                        },
                    ],
                }
            ],
        }
    ],
    "errors": [],
    "stats": {"expected": 1, "unexpected": 1, "flaky": 1},
}

GO_TEXT_LOG = """=== RUN   TestAdd
    calc_test.go:9: Add(1, 2) = 4, want 3
--- FAIL: TestAdd (0.00s)
=== RUN   TestDiv
=== RUN   TestDiv/by_zero
    calc_test.go:20: expected an error
--- FAIL: TestDiv (0.00s)
    --- FAIL: TestDiv/by_zero (0.00s)
FAIL
FAIL	example.com/calc	0.003s
--- FAIL: TestQuiet (0.01s)
    quiet_test.go:4: boom
FAIL
FAIL	example.com/quiet	0.002s
"""

PYTEST_LOG = """============================= test session starts ==============================
tests/test_calc.py F.                                                     [100%]
=========================== short test summary info ============================
FAILED tests/test_calc.py::test_add - assert 3 == 4
FAILED tests/test_calc.py::TestDiv::test_zero[a-b] - ZeroDivisionError: division by zero
ERROR tests/test_db.py - ModuleNotFoundError: No module named 'psycopg'
========================= 2 failed, 1 passed, 1 error in 0.12s =================
"""

PLAYWRIGHT_TEXT_LOG = """Running 3 tests using 1 worker

  ✓  1 [chromium] › tests/example.spec.ts:3:5 › has title (1.2s)
  ✘  2 [chromium] › tests/example.spec.ts:10:5 › navigation › get started link (5.1s)

  1) [chromium] › tests/example.spec.ts:10:5 › navigation › get started link ───────────────────

    Error: expect(locator).toBeVisible() failed

    Locator: getByRole('heading', { name: 'Installation' })
    Expected: visible

  2) [chromium] › tests/example.spec.ts:20:5 › flaky one ───────────────────

    Error: timed out

  1 failed
    [chromium] › tests/example.spec.ts:10:5 › navigation › get started link ───────────────────
  1 flaky
    [chromium] › tests/example.spec.ts:20:5 › flaky one ───────────────────
  1 passed (6.5s)
"""

JEST_LOG = """FAIL src/sum.test.js
  math
    ✕ adds 1 + 2 to equal 3 (3 ms)

  ● Console

    console.log
      hello

  ● math › adds 1 + 2 to equal 3

    expect(received).toBe(expected) // Object.is equality

    Expected: 3
    Received: 4

      at Object.toBe (src/sum.test.js:4:21)

Test Suites: 1 failed, 1 total
Tests:       1 failed, 1 total
"""

VITEST_LOG = """ FAIL  test/basic.test.ts > suite > adds numbers
AssertionError: expected 3 to be 4 // Object.is equality
 ❯ test/basic.test.ts:6:17
⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯

 Test Files  1 failed (1)
"""

CARGO_LOG = """running 2 tests
test tests::adds ... FAILED
test tests::subs ... ok

failures:

---- tests::adds stdout ----

thread 'tests::adds' panicked at src/lib.rs:12:9:
assertion `left == right` failed
  left: 3
 right: 4

failures:
    tests::adds

test result: FAILED. 1 passed; 1 failed
"""


def _names(summary: failed_tests.TestSummary) -> list[str]:
    return [t.name for t in summary.failed]


def _by_name(summary: failed_tests.TestSummary) -> dict[str, failed_tests.FailedTest]:
    return {t.name: t for t in summary.failed}


# ---------------------------------------------------------------------------
# Formats
# ---------------------------------------------------------------------------


def test_go_test_json_lists_failed_tests_subtests_and_build_failures() -> None:
    summary = summarize_log(GO_JSON_LOG)
    assert _names(summary) == [
        "example.com/calc.TestAdd",
        "example.com/calc.TestDiv/by_zero",
        "example.com/broken",
    ]
    tests = _by_name(summary)
    add = tests["example.com/calc.TestAdd"]
    assert (add.file, add.line, add.source) == ("calc_test.go", 9, "go-test-json")
    assert add.error == "calc_test.go:9: Add(1, 2) = 4, want 3"
    broken = tests["example.com/broken"]
    assert broken.file == "broken/x_test.go" and broken.line == 5
    assert "undefined: Foo" in broken.error
    assert summary.formats == ["go-test-json"]


def test_go_test_json_report_file() -> None:
    summary = summarize_report("go-test.json", GO_JSON_LOG.encode())
    assert summary is not None
    assert summary.total_failed == 3


def test_junit_report_file() -> None:
    summary = summarize_report("results/junit.xml", JUNIT_XML.encode())
    assert summary is not None
    assert _names(summary) == ["tests.test_calc.test_add", "tests.test_db.test_connect"]
    add = summary.failed[0]
    assert (add.file, add.line, add.source) == ("tests/test_calc.py", 3, "junit")
    assert add.error.splitlines()[0] == "assert 3 == 4"
    assert ">       assert add(1, 2) == 4" in add.error
    assert summary.failed[1].error == "ConnectionError: refused"


def test_junit_names_use_file_class_names_and_single_testsuite_root() -> None:
    xml = (
        b'<testsuite name="chromium"><testcase classname="example.spec.ts" name="nav &#8250; link">'
        b'<failure message="Error: timed out"/></testcase></testsuite>'
    )
    summary = summarize_report("report.xml", xml)
    assert summary is not None
    assert summary.failed[0].name == "nav › link"
    assert summary.failed[0].file == "example.spec.ts"


def test_junit_printed_to_a_log() -> None:
    log = "Run cat junit.xml\n" + JUNIT_XML + "\nexitcode '1': failure\n"
    summary = summarize_log(log)
    assert _names(summary) == ["tests.test_calc.test_add", "tests.test_db.test_connect"]


def test_playwright_json_report_file() -> None:
    summary = summarize_report("results.json", json.dumps(PLAYWRIGHT_REPORT).encode())
    assert summary is not None
    assert len(summary.failed) == 1
    test = summary.failed[0]
    assert test.name == "[chromium] navigation › get started link"
    assert (test.file, test.line, test.source) == ("example.spec.ts", 10, "playwright-json")
    assert test.error == "Error: expect(locator).toBeVisible() failed"  # colours removed


def test_playwright_json_report_global_errors() -> None:
    report = {"config": {}, "suites": [], "errors": [{"message": "Error: No tests found"}]}
    summary = summarize_report("results.json", json.dumps(report).encode())
    assert summary is not None
    assert [(t.name, t.error) for t in summary.failed] == [("(Playwright error)", "Error: No tests found")]


def test_playwright_json_printed_to_a_log() -> None:
    log = "npx playwright test --reporter=json\n" + json.dumps(PLAYWRIGHT_REPORT, indent=2) + "\n"
    summary = summarize_log(log)
    assert _names(summary) == ["[chromium] navigation › get started link"]


def test_go_test_text_output() -> None:
    summary = summarize_log(GO_TEXT_LOG)
    assert _names(summary) == [
        "example.com/calc.TestAdd",
        "example.com/calc.TestDiv/by_zero",
        "example.com/quiet.TestQuiet",
    ]
    tests = _by_name(summary)
    assert tests["example.com/calc.TestAdd"].error == "calc_test.go:9: Add(1, 2) = 4, want 3"
    assert tests["example.com/calc.TestDiv/by_zero"].error == "calc_test.go:20: expected an error"
    quiet = tests["example.com/quiet.TestQuiet"]
    assert (quiet.file, quiet.line, quiet.error) == ("quiet_test.go", 4, "quiet_test.go:4: boom")


def test_pytest_short_summary() -> None:
    summary = summarize_log(PYTEST_LOG)
    assert [(t.name, t.file, t.error) for t in summary.failed] == [
        ("test_add", "tests/test_calc.py", "assert 3 == 4"),
        ("TestDiv::test_zero[a-b]", "tests/test_calc.py", "ZeroDivisionError: division by zero"),
        ("tests/test_db.py", "tests/test_db.py", "ModuleNotFoundError: No module named 'psycopg'"),
    ]


def test_playwright_text_output_skips_flaky_tests() -> None:
    summary = summarize_log(PLAYWRIGHT_TEXT_LOG)
    assert len(summary.failed) == 1
    test = summary.failed[0]
    assert test.name == "[chromium] navigation › get started link"
    assert (test.file, test.line) == ("tests/example.spec.ts", 10)
    assert test.error.startswith("Error: expect(locator).toBeVisible() failed")
    assert "Expected: visible" in test.error


def test_jest_output_ignores_console_blocks() -> None:
    summary = summarize_log(JEST_LOG)
    assert len(summary.failed) == 1
    test = summary.failed[0]
    assert (test.name, test.file, test.line) == ("math › adds 1 + 2 to equal 3", "src/sum.test.js", 4)
    assert test.error.startswith("expect(received).toBe(expected)")


def test_vitest_output() -> None:
    summary = summarize_log(VITEST_LOG)
    assert [(t.name, t.file, t.line) for t in summary.failed] == [
        ("suite > adds numbers", "test/basic.test.ts", 6)
    ]
    assert summary.failed[0].error.startswith("AssertionError: expected 3 to be 4")


def test_cargo_test_output() -> None:
    summary = summarize_log(CARGO_LOG)
    assert [(t.name, t.file, t.line) for t in summary.failed] == [("tests::adds", "src/lib.rs", 12)]
    assert "assertion `left == right` failed" in summary.failed[0].error


def test_a_log_without_tests_has_no_failures() -> None:
    summary = summarize_log("npm ERR! missing script: lint\nError: Process completed with exit code 1.\n")
    assert summary.failed == [] and summary.total_failed == 0


def test_excerpt_is_the_end_of_the_log_without_colours() -> None:
    log = "".join(f"line {i}\n" for i in range(100)) + "\x1b[31mError: lint failed\x1b[0m\n\n"
    excerpt = failure_excerpt(log)
    lines = excerpt.splitlines()
    assert len(lines) == failed_tests.EXCERPT_LINES
    assert lines[-1] == "Error: lint failed"
    long = failure_excerpt("x" * 100_000)
    assert len(long) == failed_tests.EXCERPT_CHARS


def test_unrecognised_report_files() -> None:
    assert summarize_report("notes.txt", b"hello") is None
    assert summarize_report("data.json", b'{"a": 1}') is None
    assert summarize_report("page.xml", b"<html><body/></html>") is None
    assert summarize_report("bad.xml", b"<testsuite><testcase") is not None  # cut-off report
    assert summarize_report("junk.xml", b"\x00\x01 not xml") is None


# ---------------------------------------------------------------------------
# Hostile input
# ---------------------------------------------------------------------------

BILLION_LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
 <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
 <!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">
]>
<testsuite><testcase name="t"><failure message="&lol4;"/></testcase></testsuite>"""

EXTERNAL_ENTITY = b"""<?xml version="1.0"?>
<!DOCTYPE r [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<testsuite><testcase name="t"><failure message="&xxe;"/></testcase></testsuite>"""

EXTERNAL_DTD = b"""<?xml version="1.0"?>
<!DOCTYPE testsuite SYSTEM "http://127.0.0.1:1/evil.dtd">
<testsuite><testcase name="t"><failure message="x"/></testcase></testsuite>"""


@pytest.mark.parametrize("xml", [BILLION_LAUGHS, EXTERNAL_ENTITY, EXTERNAL_DTD])
def test_xml_with_a_dtd_is_refused(xml: bytes) -> None:
    assert summarize_report("junit.xml", xml) is None
    summary = summarize_log(xml.decode())  # printed to a log: the entities stay undefined
    assert all("lol" not in t.error and "root:" not in t.error for t in summary.failed)


def test_reports_over_the_size_limit_are_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(failed_tests, "MAX_REPORT_BYTES", 1000)
    assert summarize_report("junit.xml", JUNIT_XML.encode() + b" " * 1000) is None


def test_output_is_bounded() -> None:
    cases = "".join(
        f'<testcase classname="c" name="{"n" * 1000}{i}"><failure message="{"e" * 5000}"/></testcase>'
        for i in range(MAX_TESTS * 3)
    )
    summary = summarize_report("junit.xml", f"<testsuite>{cases}</testsuite>".encode())
    assert summary is not None
    assert len(summary.failed) == MAX_TESTS
    assert summary.total_failed == MAX_TESTS * 3 and summary.truncated
    assert all(len(t.name) <= MAX_NAME_CHARS for t in summary.failed)
    assert all(len(t.error) <= MAX_ERROR_CHARS for t in summary.failed)


def test_deeply_nested_json_does_not_crash() -> None:
    deep = b"[" * 100_000 + b"]" * 100_000
    assert summarize_report("results.json", b'{"suites": ' + deep + b"}") is None
    nested: dict[str, Any] = {"title": "leaf", "specs": []}
    for _ in range(500):
        nested = {"title": "s", "suites": [nested]}
    summary = summarize_report("results.json", json.dumps({"suites": [nested]}).encode())
    assert summary is not None and summary.failed == []


def test_huge_hostile_log_is_read_quickly() -> None:
    noise = ("FAILED " + "a" * 20_000 + "\n") * 50 + ("  1) " + "› " * 5000 + "\n") * 50
    noise += "--- FAIL: " * 10_000 + "\n" + ("{\"Action\": " * 1000 + "\n") * 50
    spaces = " " * 15_000
    for line in (
        f"  1) [p] › a.ts:1:1 › t{spaces}x",
        f"FAIL a{spaces}b",
        f" FAIL  a > b{spaces}x",
        f"  ● a{spaces}x",
        "FAILED " + ".py" * 5000,
        "---- " + "a" * 15_000,
    ):
        noise += (line + "\n") * 40
    started = time.monotonic()
    summarize_log(noise)
    assert time.monotonic() - started < 5


def test_mask_runs_before_text_is_shortened() -> None:
    secret = "s3cr3t-value-123"
    xml = (
        '<testsuite><testcase name="t"><failure message="token &#115;3cr3t-value-123 rejected">'
        + "x" * 590 + secret + "</failure></testcase></testsuite>"
    )
    summary = summarize_report("junit.xml", xml.encode(), mask=lambda s: s.replace(secret, "***"))
    assert summary is not None
    error = summary.failed[0].error
    assert "token *** rejected" in error
    assert "s3cr" not in error


# ---------------------------------------------------------------------------
# MCP, API and run page
# ---------------------------------------------------------------------------


def _add_run(app: FastAPI, steps: list[dict[str, Any]], *, private: bool = False, secrets: dict[str, str] | None = None) -> str:
    svc = app.state.service
    if svc.db.get_repo_by_name("app") is None:
        svc.create_repo_admin(
            name="app", git_url="https://github.com/example/app.git", secrets_dict=secrets or {}
        )
    row = svc.db.get_repo_by_name("app")
    run_id = svc.db.create_run(
        repo_id=row["id"], repo_name="app", requested_ref="main", workflow_path=None,
        event_name=None, is_private=private, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]
    for step in steps:
        svc.db.upsert_step_log(run_id, **step)
    svc.db.finish_run(run_id, status="failed", exit_code=1, error_message="Workflow failed")
    return run_id


def _bearer(app: FastAPI, role: str = "operator") -> dict[str, str]:
    _, token = app.state.service.create_token(name=f"{role}-token", role=role)
    return {"Authorization": f"Bearer {token}"}


def _mcp(client: TestClient, headers: dict[str, str], run_id: str) -> dict[str, Any]:
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_run_failures", "arguments": {"run_id": run_id}},
        },
        headers=headers,
    )
    assert resp.status_code == 200
    return resp.json()


def _step(job: str, step_id: str, name: str, status: str, log: str) -> dict[str, Any]:
    return {
        "job_id": job, "job_name": job.title(), "step_id": step_id, "step_name": name,
        "status": status, "exit_code": 1 if status == "failed" else 0, "append_text": log,
    }


@pytest.mark.parametrize(
    "log, expected",
    [
        (GO_JSON_LOG, "example.com/calc.TestAdd"),
        ("Run cat junit.xml\n" + JUNIT_XML, "tests.test_calc.test_add"),
        (json.dumps(PLAYWRIGHT_REPORT, indent=2), "[chromium] navigation › get started link"),
    ],
    ids=["go-test-json", "junit", "playwright-json"],
)
def test_one_small_mcp_call_returns_a_failed_runs_tests(
    app_instance: FastAPI, client: TestClient, log: str, expected: str
) -> None:
    noise = "".join(f"ok line {i}\n" for i in range(20_000))
    run_id = _add_run(
        app_instance,
        [
            _step("build", "1", "Install", "passed", noise),
            _step("test", "1", "Run tests", "failed", noise + log),
            _step("test", "__job__", "Job Setup / Summary", "failed", "Job failed\n"),
        ],
    )
    body = _mcp(client, _bearer(app_instance, "viewer"), run_id)
    result = body["result"]["structuredContent"]
    assert result["failed_tests"][0]["name"] == expected
    assert result["failed_tests"][0]["job"] == "Test"
    assert result["failed_tests"][0]["step"] == "Run tests"
    # A failed step with tests gets no excerpt; the job summary step isn't listed.
    assert [(s["step"], s["excerpt"]) for s in result["failed_steps"]] == [("Run tests", None)]
    assert len(json.dumps(body)) < 10_000
    assert expected in failed_tests.failures_text(failed_tests.RunFailuresResponse(**result))


def test_failed_steps_without_tests_get_an_excerpt(app_instance: FastAPI, client: TestClient) -> None:
    run_id = _add_run(
        app_instance,
        [
            _step("lint", "1", "Lint", "failed", "checking\nsrc/a.py:3:1: E302 expected 2 blank lines\n"),
            _step("test", "1", "Unit", "failed", PYTEST_LOG),
            _step("test", "2", "Integration", "failed", "starting db\nError: db did not start\n"),
        ],
    )
    resp = client.get(f"/api/v1/runs/{run_id}/failures", headers=_bearer(app_instance))
    assert resp.status_code == 200
    data = resp.json()
    assert data["failed_tests_total"] == 3 and data["formats"] == ["pytest"]
    steps = {s["step"]: s for s in data["failed_steps"]}
    assert steps["Lint"]["excerpt"].endswith("E302 expected 2 blank lines")
    assert steps["Unit"]["excerpt"] is None and steps["Unit"]["failed_tests"] == 3
    # Tests were found in this job, so its other failed step needs no excerpt.
    assert steps["Integration"]["excerpt"] is None
    text = failed_tests.failures_text(failed_tests.RunFailuresResponse(**data))
    assert "Lint / Lint failed; no test results found" in text


def test_failures_follow_the_log_access_rules(app_instance: FastAPI, client: TestClient) -> None:
    run_id = _add_run(app_instance, [_step("test", "1", "Unit", "failed", PYTEST_LOG)], private=True)
    viewer = _bearer(app_instance, "viewer")
    assert client.get(f"/api/v1/runs/{run_id}/failures", headers=viewer).status_code == 403
    body = _mcp(client, viewer, run_id)
    assert body["error"]["data"]["http_status"] == 403
    assert "test_add" not in json.dumps(body)
    assert client.get(f"/api/v1/runs/{run_id}/failures").status_code == 401
    assert client.get("/api/v1/runs/run_missing/failures", headers=viewer).status_code == 404
    operator = _bearer(app_instance, "operator")
    assert client.get(f"/api/v1/runs/{run_id}/failures", headers=operator).status_code == 200
    audit = [(e["action"], e["result"]) for e in app_instance.state.db.list_audit_logs(limit=5)]
    assert ("runs.failures", "denied:private_run") in audit
    assert ("runs.failures", "ok") in audit


def test_secrets_are_masked_in_the_summary(app_instance: FastAPI, client: TestClient) -> None:
    secret = "sk_live_FailedTestSecret_998877"
    encoded = "".join(f"&#{ord(c)};" for c in secret)  # an XML report can spell it with escapes
    xml = (
        f'<testsuite><testcase classname="tests" name="test_{secret}">'
        f'<failure message="bad key {encoded}">{secret}</failure></testcase></testsuite>'
    )
    run_id = _add_run(
        app_instance,
        [
            _step("test", "1", "Unit", "failed", xml),
            _step("lint", "1", f"Lint {secret}", "failed", f"key={secret}\n"),
        ],
        secrets={"STRIPE": secret},
    )
    headers = _bearer(app_instance)
    surfaces = [
        client.get(f"/api/v1/runs/{run_id}/failures", headers=headers).text,
        json.dumps(_mcp(client, headers, run_id)),
        # The run page's failures card and its step names.
        client.get(f"/admin/api/runs/{run_id}/report").text,
        client.get(f"/admin/api/runs/{run_id}").text,
    ]
    for text in surfaces:
        assert secret not in text
        assert "FailedTestSecret" not in text
    assert "bad key ***" in surfaces[0]


def test_run_report_gives_the_summary_as_text(app_instance: FastAPI, client: TestClient) -> None:
    log = PYTEST_LOG.replace("assert 3 == 4", "<script>alert(1)</script>")
    run_id = _add_run(app_instance, [_step("test", "1", "Unit", "failed", log)])
    resp = client.get(f"/admin/api/runs/{run_id}/report")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    report = resp.json()
    assert "test_add" in [t["name"] for t in report["failures"]["failed_tests"]]
    assert "Test / Unit: test_add (tests/test_calc.py)" in report["failures_text"]
    # Plain text for the app to show as text, never HTML.
    assert "<script>alert(1)</script>" in report["failures_text"]
    assert "&lt;script&gt;" not in report["failures_text"]


def test_run_report_has_no_summary_for_passed_runs(app_instance: FastAPI, client: TestClient) -> None:
    run_id = _add_run(app_instance, [_step("test", "1", "Unit", "passed", PYTEST_LOG)])
    report = client.get(f"/admin/api/runs/{run_id}/report").json()
    assert report["failures"] is None and report["failures_text"] == ""
    data = client.get(f"/api/v1/runs/{run_id}/failures", headers=_bearer(app_instance)).json()
    assert data["failed_tests"] == [] and data["failed_steps"] == []
