"""Review 4: the failed test summary stays cheap on hostile logs and reports (ACT-35).

A job controls its own log and the reports it keeps, and summaries are built in the shared pool
that reads logs, on every run page view and every API or MCP call. These are the review's probes
with smaller inputs; the old code still took seconds on each.
"""

from __future__ import annotations

import io
import json
import time
import tracemalloc
import zipfile
from typing import Any

from fastapi import FastAPI

from act_ci import failed_tests
from act_ci import service as service_module
from act_ci.artifact_reports import iter_artifact_reports, zip_directory_size
from act_ci.db import LOG_CLEARED_PREFIX
from act_ci.failed_tests import SummaryBudget, build_run_failures, summarize_log, summarize_report
from act_ci.security import SecretMasker
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.test_failed_tests import _add_run, _step

RUN = {"id": "run_x", "repo_name": "r", "status": "failed", "is_private": 0}


def _timed(func: Any, *args: Any, **kwargs: Any) -> tuple[Any, float]:
    started = time.perf_counter()
    result = func(*args, **kwargs)
    return result, time.perf_counter() - started


# ---- A1: repeated go test failures and the Go file search ----


def test_repeated_go_failures_are_dropped_before_any_work() -> None:
    """Each repeated ``--- FAIL`` line searched the same 8 KB again with a backtracking
    regular expression (39 s for 10,000 lines; about 5 s for these 1,500)."""
    lines = ["=== RUN   TestX", "    " + "a" * 8100]
    lines += ["--- FAIL: TestX (0.00s)"] * 1500
    lines.append("FAIL")
    log = "\n".join(lines) + "\n"
    step = {
        "job_id": "test", "job_name": "test", "step_id": "s1", "step_name": "go test",
        "status": "failed", "exit_code": 1, "log_text": log,
    }
    view, took = _timed(build_run_failures, RUN, [step], lambda s: s)
    assert took < 1.0, f"summary took {took:.1f}s"
    assert view.failed_tests_total == 1 and not view.incomplete


def test_go_file_search_is_linear_on_long_output() -> None:
    """1,500 different failed tests, each with 8 KB of output and no file name: about 5 s with
    the old regular expression."""
    events = []
    for i in range(1500):
        events.append(json.dumps({"Action": "output", "Package": "p", "Test": f"T{i}", "Output": "a" * 8000}))
        events.append(json.dumps({"Action": "fail", "Package": "p", "Test": f"T{i}"}))
    data = "\n".join(events).encode()
    summary, took = _timed(summarize_report, "go.json", data)
    assert took < 1.5, f"summary took {took:.1f}s"
    assert summary is not None and summary.total_failed == 1500 and not summary.incomplete


def test_go_file_is_still_found() -> None:
    assert failed_tests._go_file("x\n    calc_test.go:12: got 3\n") == ("calc_test.go", 12)
    assert failed_tests._go_file("at ./pkg/a-b/c.d_test.go:7 ok") == ("./pkg/a-b/c.d_test.go", 7)
    assert failed_tests._go_file("no file .go: here, x.go:12345678") == (None, None)
    path = "d/" * 150 + "f.go"
    file, line = failed_tests._go_file(f"{path}:3")
    assert file == path[-(200 + 3):] and line == 3  # the path part before ".go" is at most 200


# ---- A2: Playwright names built before they're cut ----


def _playwright(title_chars: int, tests: int) -> str:
    return json.dumps({
        "config": {},
        "suites": [{"title": "T" * title_chars, "specs": [
            {"title": "s", "tests": [{"status": "unexpected"}] * tests}
        ]}],
    }, indent=0)


def test_playwright_report_in_a_step_log_is_fast() -> None:
    text = "{\n" + _playwright(1_000_000, 30_000)[2:]
    assert len(text) < 2 * 1024 * 1024  # fits in one stored step log
    summary, took = _timed(summarize_log, text)
    assert took < 1.0, f"log summary took {took:.1f}s"
    assert summary.total_failed == 1 and len(summary.failed[0].name) <= failed_tests.MAX_NAME_CHARS


def test_playwright_report_artifact_is_fast() -> None:
    data = _playwright(4_000_000, 100_000).encode()
    summary, took = _timed(summarize_report, "results.json", data, mask=lambda s: s)
    assert took < 1.5, f"report summary took {took:.1f}s"
    assert summary is not None and summary.total_failed == 1


def test_playwright_nodes_are_counted_inside_a_spec() -> None:
    tests = [{"status": "unexpected", "projectName": f"p{i}"} for i in range(failed_tests.MAX_PLAYWRIGHT_NODES + 50)]
    report = {"suites": [{"title": "s", "specs": [{"title": "t", "tests": tests}]}]}
    summary = summarize_report("results.json", json.dumps(report).encode())
    assert summary is not None
    assert summary.total_failed < failed_tests.MAX_PLAYWRIGHT_NODES


# ---- A3: zips with a huge central directory ----


class _Kept:
    def __init__(self, path: str, size: int) -> None:
        self.id = 1
        self.run_id = "run_x"
        self.artifact = "report"
        self.path = path
        self.size_bytes = size


class _Store:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def list_files(self, run_id: str) -> list[_Kept]:
        return [_Kept("report.zip", len(self.data))]

    def open_file(self, kept: _Kept) -> io.BytesIO:
        return io.BytesIO(self.data)


def _zip(entries: int, report: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        if report:
            z.writestr("junit.xml", '<testsuite><testcase name="t"><failure message="m"/></testcase></testsuite>')
        for i in range(entries):
            z.writestr(zipfile.ZipInfo(format(i, "x")), b"")
    return buf.getvalue()


def test_zip_with_many_entries_is_skipped_without_parsing_its_directory() -> None:
    """zipfile parses every central directory entry when it opens a zip (about 19 s and 630 MB
    per request for a 100 MB zip). 66,000 entries also needs the zip64 end record."""
    data = _zip(66_000, report=True)
    assert zip_directory_size(io.BytesIO(data))[0] == 66_001  # type: ignore[index]
    tracemalloc.start()
    try:
        reports, took = _timed(lambda: list(iter_artifact_reports(_Store(data), "run_x")))  # type: ignore[arg-type]
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert reports == []
    assert peak < 4 * 1024 * 1024, f"peak {peak // 1024} KB"
    assert took < 0.5


def test_small_zip_reports_are_still_read() -> None:
    data = _zip(10, report=True)
    reports = list(iter_artifact_reports(_Store(data), "run_x"))  # type: ignore[arg-type]
    assert [r.file_name for r in reports] == ["junit.xml"]


def test_zip_end_records_that_cant_be_read_skip_the_zip() -> None:
    assert zip_directory_size(io.BytesIO(b"not a zip at all")) is None
    data = _zip(3)
    broken = data[:-22] + b"PK\x05\x06" + b"\xff" * 18  # claims zip64, has no zip64 record
    assert zip_directory_size(io.BytesIO(broken)) is None


# ---- A6: a secret cut in half before it's masked ----


def test_secret_crossing_the_cut_is_masked_whole() -> None:
    secret = "hunter2&tokenABCDEFGH"
    masker = SecretMasker([secret])
    pad = 8192 - (len(secret) - 1)  # the cut lands one character before the secret's end
    body = " " * pad + secret.replace("&", "&amp;")
    xml = (
        '<testsuite name="s"><testcase name="t" classname="c">'
        f'<failure message="boom">{body}</failure></testcase></testsuite>'
    ).encode()
    summary = summarize_report("junit.xml", xml, mask=masker.mask)
    assert summary is not None
    error = summary.failed[0].error
    assert secret[:6] not in error
    # The same in a JSON string, where the secret is escaped in the raw file.
    quoted = 'pa"ss-' + "x" * 20
    masker = SecretMasker([quoted])
    message = " " * (8192 - 10) + quoted
    report = {"suites": [{"title": "s", "specs": [{"title": "t", "tests": [
        {"status": "unexpected", "results": [{"error": {"message": message}}]}
    ]}]}]}
    summary = summarize_report("results.json", json.dumps(report).encode(), mask=masker.mask)
    assert summary is not None and quoted[:8] not in summary.failed[0].error


# ---- Time budget ----


def test_a_spent_budget_returns_a_partial_summary_marked_incomplete() -> None:
    log = "--- FAIL: TestA (0.00s)\n--- FAIL: TestB (0.00s)\nFAIL\tp\t0.1s\n"
    step = {
        "job_id": "test", "job_name": "test", "step_id": "s1", "step_name": "go test",
        "status": "failed", "exit_code": 1, "log_text": log,
    }
    full = build_run_failures(RUN, [step], lambda s: s)
    assert full.failed_tests_total == 2 and not full.incomplete and not full.truncated

    clock = iter([0.0] + [10.0] * 1000)
    spent = SummaryBudget(1.0, clock=lambda: next(clock))
    partial = build_run_failures(RUN, [step], lambda s: s, budget=spent)
    assert partial.incomplete and partial.truncated
    assert "stopped early" in failed_tests.failures_text(partial)


# ---- A finished run's summary is built once ----


def test_finished_runs_summary_is_cached_until_its_logs_change(
    app_instance: FastAPI, monkeypatch: Any
) -> None:
    calls: list[str] = []
    real = service_module.build_run_failures

    def counting(row: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        calls.append(row["id"])
        return real(row, *args, **kwargs)

    monkeypatch.setattr(service_module, "build_run_failures", counting)
    svc = app_instance.state.service
    run_id = _add_run(
        app_instance,
        [_step("test", "1", "Run tests", "failed", "--- FAIL: TestA (0.00s)\nFAIL\tp\t0.1s\n")],
    )
    first = svc.get_run_failures(ADMIN_PRINCIPAL, run_id)
    second = svc.get_run_failures(ADMIN_PRINCIPAL, run_id)
    assert calls == [run_id]
    assert first == second and first.failed_tests_total == 1

    # Clearing the logs (log retention) builds it again.
    svc.db.clear_run_logs_older_than("9999-01-01T00:00:00Z", f"{LOG_CLEARED_PREFIX} by retention]")
    cleared = svc.get_run_failures(ADMIN_PRINCIPAL, run_id)
    assert calls == [run_id, run_id]
    assert cleared.failed_tests_total == 0

    # A run that's still running is never cached.
    row = svc.db.get_repo_by_name("app")
    active = svc.db.create_run(
        repo_id=row["id"], repo_name="app", requested_ref="main", workflow_path=None,
        event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]
    svc.db.upsert_step_log(active, **_step("test", "1", "Run tests", "failed", "x\n"))
    svc.get_run_failures(ADMIN_PRINCIPAL, active)
    svc.get_run_failures(ADMIN_PRINCIPAL, active)
    assert calls.count(active) == 2


def test_an_incomplete_summary_is_not_cached(app_instance: FastAPI, monkeypatch: Any) -> None:
    """A summary cut short by the work limit (e.g. on a busy server) is built again next time."""
    calls: list[str] = []
    real = service_module.build_run_failures

    def spent_budget(row: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        calls.append(row["id"])
        clock = iter([0.0] + [10.0] * 1000)
        kwargs["budget"] = SummaryBudget(1.0, clock=lambda: next(clock))
        return real(row, *args, **kwargs)

    monkeypatch.setattr(service_module, "build_run_failures", spent_budget)
    svc = app_instance.state.service
    run_id = _add_run(
        app_instance,
        [_step("test", "1", "Run tests", "failed", "--- FAIL: TestA (0.00s)\nFAIL\tp\t0.1s\n")],
    )
    assert svc.get_run_failures(ADMIN_PRINCIPAL, run_id).incomplete
    assert svc.get_run_failures(ADMIN_PRINCIPAL, run_id).incomplete
    assert calls == [run_id, run_id]
