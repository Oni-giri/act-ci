"""The UI speed harness's non-browser parts (ACT-44): seed data, log growth, page definitions,
the Jinja baseline and its comparison, statistics and server timing. The browser measures themselves live in scripts/ui_bench and
aren't run here."""

from __future__ import annotations

import http.client
import json
import os
import platform
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import github_store, insights, schedules
from act_ci.app import create_app
from act_ci.db import MAX_STEP_LOG_CHARS
from scripts.ui_bench.__main__ import parse_args, poll_patterns
from scripts.ui_bench.baseline import BASELINE_FILE, compare, comparison_markdown, load_baseline
from scripts.ui_bench.child import load_factory
from scripts.ui_bench.pages import PAGES_DIR, load_pages
from scripts.ui_bench.seed import (
    LIVE_STEP_MAX_CHARS,
    LIVE_STEP_START_CHARS,
    LogGrower,
    seed,
    step_chars,
)
from scripts.ui_bench.server import TimingMiddleware, bench_settings, find_build, idle_rss, serve_build
from tests import spa_build
from tests.spa_build import INDEX_MARKER, serve_fake_build
from scripts.ui_bench.stats import markdown_report, percentile, summarize, summarize_samples


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    app = create_app(bench_settings(tmp_path_factory.mktemp("ui-bench") / "data"))
    serve_fake_build(app, tmp_path_factory.mktemp("ui-bench-spa"))
    result = seed(app)
    # As a browser on this computer (no admin password: only local requests are allowed).
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        yield app, result, client


def test_bench_settings_cannot_reach_docker_or_start_the_worker(tmp_path: Path) -> None:
    s = bench_settings(tmp_path)
    assert s.docker_host == "unix:///nonexistent/docker.sock"
    assert s.enable_worker is False and s.prune_interval_seconds == 0
    assert s.host == "127.0.0.1"


def test_seed_has_200_runs_in_every_status(seeded) -> None:
    app, result, _ = seeded
    counts = result.counts
    assert counts["runs"] == 200
    for status in ("queued", "running", "passed", "failed", "cancelled", "timed_out"):
        assert counts[f"runs_{status}"] >= 1, status
    assert counts["runs_running"] == 2
    with app.state.db.connection() as conn:
        multi_job = conn.execute(
            "SELECT COUNT(*) FROM (SELECT run_id FROM run_steps GROUP BY run_id "
            "HAVING COUNT(DISTINCT job_id) > 1)"
        ).fetchone()[0]
        overlays = conn.execute("SELECT COUNT(*) FROM runs WHERE has_overlay = 1").fetchone()[0]
        private = conn.execute("SELECT COUNT(*) FROM runs WHERE is_private = 1").fetchone()[0]
        failed_steps = conn.execute("SELECT COUNT(*) FROM run_steps WHERE status = 'failed'").fetchone()[0]
        reruns = conn.execute("SELECT COUNT(*) FROM runs WHERE rerun_of_run_id IS NOT NULL").fetchone()[0]
    assert multi_job >= 50 and overlays >= 20 and private >= 10 and failed_steps >= 40 and reruns == 1


def test_seed_covers_repos_credentials_limits_schedules_tokens_and_activity(seeded) -> None:
    app, result, _ = seeded
    db = app.state.db
    repos = db.list_repos()
    assert len(repos) == 8
    assert {r["credential_type"] for r in repos} == {"global", "none", "token", "deploy_key"}
    assert sum(1 for r in repos if r["encrypted_secrets"]) >= 6
    assert db.get_global_git_credential()["encrypted_git_credential"]
    assert sum(len(db.list_workflow_resource_limits(r["id"])) for r in repos) >= 5
    assert len(schedules.list_schedule_rows(app.state.service)) >= 10
    tokens = db.list_tokens()
    assert len(tokens) == 6 and any(t["revoked_at"] for t in tokens)
    assert {t["role"] for t in tokens} == {"operator", "viewer"}
    assert db.count_audit_logs() >= 400


def test_seed_keeps_artifacts_and_github_settings(seeded) -> None:
    app, result, _ = seeded
    db = app.state.db
    assert len(app.state.service.artifact_store().list_files(result.ids["featured_run"])) == 3
    gh = github_store.get_settings(db)
    assert gh["encrypted_read_token"] and gh["encrypted_status_token"] and gh["webhook_enabled"]
    assert len(github_store.list_pr_commits(db, limit=100)) == 12
    assert insights.get_impact_settings(db)["rate_per_minute"] == 0.008


def test_seed_never_stores_secrets_in_plain_text(seeded) -> None:
    app, _, _ = seeded
    with app.state.db.connection() as conn:
        dump = "\n".join(conn.iterdump())
    for plain in ("bench-secret-0-0-value", "github_pat_bench_read", "ghp_bench_repo_token",
                  "github_pat_bench_global", "bench-webhook-secret", "YmVuY2gta2V5"):
        assert plain not in dump, plain


def test_live_steps_start_near_2_mib_and_grow_without_passing_the_cap(seeded) -> None:
    app, result, _ = seeded
    db = app.state.db
    big, small = result.live_steps
    assert step_chars(db, big) == LIVE_STEP_START_CHARS
    assert LIVE_STEP_MAX_CHARS < MAX_STEP_LOG_CHARS
    grower = LogGrower(db, result.live_steps, chunk_chars=1024, interval=0.01)
    before = [step_chars(db, s) for s in result.live_steps]
    grower.tick()
    assert [step_chars(db, s) for s in result.live_steps] == [b + 1024 for b in before]
    grower.top_up(big, MAX_STEP_LOG_CHARS * 2)
    assert step_chars(db, big) == LIVE_STEP_MAX_CHARS
    assert grower.append(big, 1024) == 0  # full: no more growth, never truncated
    with db.connection() as conn:
        status = conn.execute(
            "SELECT status FROM run_steps WHERE run_id = ? AND step_id = ?", (big.run_id, big.step_id)
        ).fetchone()[0]
    assert status == "running"


def test_log_grower_thread_appends_at_a_steady_rate(tmp_path: Path) -> None:
    app = create_app(bench_settings(tmp_path / "data"))
    result = seed(app, runs=20, live_step_chars=4096)
    db = app.state.db
    step = result.live_steps[0]
    grower = LogGrower(db, [step], chunk_chars=100, interval=0.02)
    grower.start()
    try:
        import time

        deadline = time.monotonic() + 5
        while grower.appends < 5 and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        grower.stop()
    assert not grower.running
    assert grower.appends >= 5
    assert step_chars(db, step) == 4096 + 100 * grower.appends


def test_react_page_urls_serve_the_app_in_the_seeded_app(seeded) -> None:
    """Every page URL serves index.html with the seeded data's IDs (the harness requests each once
    first and stops on anything but 200). The pages themselves are checked in a real browser."""
    _app, result, client = seeded
    ui, pages = load_pages(PAGES_DIR / "react.json", result.ids)
    assert ui == "react"
    for p in pages:
        resp = client.get(p.url, headers={"Accept": "text/html"})
        assert resp.status_code == 200, p.name
        assert INDEX_MARKER in resp.text, p.name
    live = next(p for p in pages if p.name == "run-live")
    run = result.ids["live_run"]
    assert any(re.search(rx, f"/admin/api/runs/{run}") for rx in live.poll)
    assert any(re.search(rx, f"/admin/api{live.url}/logs") for rx in live.poll)


def test_react_page_definitions_use_the_baseline_names_and_urls(seeded) -> None:
    """Same names and addresses as the Jinja baseline's pages, so results compare row by row."""
    _app, result, _client = seeded
    _, pages = load_pages(PAGES_DIR / "react.json", result.ids)
    baseline = load_baseline()
    assert {"runs", "run", "run-live"} <= {p.name for p in pages}
    for p in pages:
        template = baseline["pages"][p.name]
        assert p.url == re.sub(r"\{(\w+)\}", lambda m: result.ids[m.group(1)], template), p.name


def test_the_jinja_page_set_is_gone_but_its_numbers_are_kept() -> None:
    assert not (PAGES_DIR / "jinja.json").exists()
    baseline = load_baseline(BASELINE_FILE)
    assert baseline["ui"] == "jinja"
    assert {"runs", "run", "run-live", "repos", "repo-limits", "repo-schedules", "impact",
            "tokens", "activity", "github", "backup"} == set(baseline["pages"])
    states = {run["state"] for run in baseline["runs"].values()}
    assert states == {"active", "idle"}
    for name, run in baseline["runs"].items():
        assert run["iterations"] == 20, name
        for measure in ("first_load", "navigate", "revisit", "back"):
            for page in baseline["pages"]:
                paint = run["measures"][measure][page]["summary"]["paint_ms"]
                assert paint["n"] == 20 and paint["median"] > 0 and paint["p95"] >= paint["median"]
        live = run["measures"]["live"]["run-live"]["summary"]
        assert live["body_bytes"]["median"] > 2_000_000  # Jinja sent the whole step every time
        assert set(run["measures"]["rss"]) == {"before_browser", "after_browser"}
        # Summaries only: no samples in the repository.
        assert "samples" not in json.dumps(run)


def _react_result(state: str, **paint) -> dict:
    def entry(median: float, p95: float, key: str = "paint_ms") -> dict:
        return {"summary": {key: {"n": 20, "median": median, "p95": p95}}}

    return {
        "state": state,
        "measures": {
            "first_load": {"runs": entry(*paint.get("first_load", (50.0, 60.0)))},
            "navigate": {"runs": entry(*paint.get("navigate", (80.0, 150.0)))},
            "revisit": {"runs": entry(*paint.get("revisit", (20.0, 40.0)))},
            "back": {"runs": entry(30.0, 45.0)},
            "live": {"run-live": {"summary": {"body_bytes": {"median": 1500, "p95": 2000},
                                              "server_ms": {"median": 3.0, "p95": 4.0}}}},
            "rss": {"before_browser": {"rss_mib_median": paint.get("rss", 85.0)}},
        },
    }


def test_comparison_puts_react_next_to_jinja_and_checks_the_gates() -> None:
    baseline = load_baseline()
    name, checks = compare(_react_result("active"), baseline)
    assert name == "active-1"
    by_key = {(c.measure, c.page): c for c in checks}
    jinja_runs = baseline["runs"]["active-1"]["measures"]["first_load"]["runs"]["summary"]["paint_ms"]
    first = by_key[("first_load", "runs")]
    assert first.jinja == f"{jinja_runs['median']:.0f} / {jinja_runs['p95']:.0f}"
    assert first.react == "50 / 60" and first.ok is True
    assert by_key[("navigate", "runs")].ok is True and by_key[("revisit", "runs")].ok is True
    assert by_key[("back", "runs")].ok is None  # shown, no gate
    assert by_key[("live", "run-live")].ok is True
    assert by_key[("rss", "before_browser")].ok is True  # Jinja: 80.3 MiB
    assert "Every gate passed" in comparison_markdown(_react_result("active"), baseline)

    slow = _react_result("idle", first_load=(500.0, 600.0), navigate=(100.0, 250.0),
                         revisit=(20.0, 60.0), rss=200.0)
    name, checks = compare(slow, baseline)
    assert name == "idle-1"
    failed = {(c.measure, c.page) for c in checks if c.ok is False}
    assert failed == {("first_load", "runs"), ("navigate", "runs"), ("revisit", "runs"),
                      ("rss", "before_browser")}
    text = comparison_markdown(slow, baseline)
    assert "4 gate(s) failed" in text and "| revisit | runs |" in text and "**FAIL**" in text


def test_the_harness_serves_a_react_build(tmp_path: Path) -> None:
    app = create_app(bench_settings(tmp_path / "data"))
    with pytest.raises(SystemExit, match="npm run build"):
        serve_build(app, tmp_path / "nothing-here")
    build = serve_fake_build(create_app(bench_settings(tmp_path / "data2")), tmp_path / "spa")
    assert serve_build(app, build)
    assert app.state.spa.dist_dir == build
    assert find_build(build) == build


def test_page_definitions_reject_unknown_placeholders_and_bad_via(tmp_path: Path) -> None:
    def write(pages) -> Path:
        path = tmp_path / "pages.json"
        path.write_text(json.dumps({"ui": "x", "pages": pages}))
        return path

    page = {"name": "a", "url": "/a/{nope}", "via": "b", "link": "a", "ready": {"selectors": ["h1"]}}
    other = {"name": "b", "url": "/b", "via": "a", "link": "a", "ready": {"selectors": ["h1"]}}
    with pytest.raises(ValueError, match="unknown placeholder"):
        load_pages(write([page, other]), {})
    with pytest.raises(ValueError, match="invalid 'via'"):
        load_pages(write([{**page, "url": "/a", "via": "zzz"}, other]), {})
    with pytest.raises(ValueError, match="no ready check"):
        load_pages(write([{**page, "url": "/a", "ready": {}}, other]), {})


def test_percentiles_and_summaries() -> None:
    values = list(range(1, 21))  # 1..20
    assert percentile(values, 50) == 10.5
    assert percentile(values, 95) == pytest.approx(19.05)
    assert percentile([5.0], 95) == 5.0
    s = summarize(values)
    assert s["n"] == 20 and s["median"] == 10.5 and s["p95"] == 19.05 and s["max"] == 20
    multi = summarize_samples([{"a": 1, "b": 2, "flag": True}, {"a": 3, "b": 4, "flag": False}])
    assert set(multi) == {"a", "b"} and multi["a"]["median"] == 2


def test_markdown_report_lists_measures() -> None:
    sample = {"ready_ms": 10.0, "paint_ms": 12.0, "ttfb_ms": 2.0, "dcl_ms": 8.0, "transfer_bytes": 2048}
    result = {
        "ui": "react", "state": "active", "iterations": 1, "warmup": 0, "duration_s": 1.0,
        "growth": "off", "seed": {"counts": {"runs": 200, "repos": 8}},
        "environment": {"started_at": "now", "load_before": [0.1], "cpus": 2},
        "measures": {
            "first_load": {"runs": {"samples": [sample], "summary": summarize_samples([sample])}},
            "live": {"run-live": {
                "samples": [], "step_chars_before": 1024, "step_chars_after": 2048,
                "summary": summarize_samples([{"server_ms": 3.0, "body_bytes": 4096}]),
            }},
            "rss": {"before_browser": {"rss_mib_median": 80.0}},
        },
    }
    text = markdown_report(result)
    assert "| runs | 10 / 10 | 12 / 12 |" in text
    assert "| run-live | 1 | 4.0 / 4.0 |" in text
    assert "| before_browser | 80.0 |" in text


def test_timing_middleware_records_server_time_and_body_size(tmp_path: Path) -> None:
    app = create_app(bench_settings(tmp_path / "data"))
    timed = TimingMiddleware(app)
    with TestClient(timed) as client:
        resp = client.get("/healthz")
    assert resp.status_code == 200
    assert re.fullmatch(r"app;dur=\d+\.\d\d", resp.headers["server-timing"])
    [record] = timed.matching([r"^/healthz$"])
    assert record.status == 200 and record.body_bytes == len(resp.content) and record.server_ms > 0
    assert timed.matching([r"^/runs"]) == []


def test_cli_selects_pages_and_measures() -> None:
    args = parse_args(["--pages", "runs,repos", "--measures", "first_load,live", "--iterations", "20"])
    assert args.pages == "runs,repos" and args.measures == ["first_load", "live"]
    assert parse_args([]).measures == ["first_load", "navigate", "revisit", "back", "live", "rss"]
    with pytest.raises(SystemExit):
        parse_args(["--measures", "nonsense"])


def test_timing_middleware_keeps_only_matching_paths_and_a_bounded_number(tmp_path: Path) -> None:
    app = create_app(bench_settings(tmp_path / "data"))
    timed = TimingMiddleware(app, keep=[r"^/healthz$"], max_records=3)
    with TestClient(timed) as client:
        for _ in range(5):
            client.get("/healthz")
        resp = client.get("/login")
    assert "server-timing" in resp.headers  # every response still gets the header
    assert len(timed.records) == 3
    assert {r.path for r in timed.records} == {"/healthz"}
    assert timed.matching([r"^/healthz$"], since=timed.now()) == []


def test_poll_patterns_are_read_from_the_page_files() -> None:
    assert poll_patterns(PAGES_DIR / "react.json") == ["^/admin/api/runs/[^/]+$", "^/admin/api/runs/[^/]+/logs$"]


def test_app_factory_loads_from_a_module_or_a_file(tmp_path: Path) -> None:
    assert load_factory("act_ci.app:create_app") is create_app
    factory = tmp_path / "factory.py"
    factory.write_text("def make(settings):\n    return ('made', settings)\n", encoding="utf-8")
    assert load_factory(f"{factory}:make")(1) == ("made", 1)
    with pytest.raises(ValueError):
        load_factory("act_ci.app")


def test_idle_rss_asks_the_process_to_collect_then_reads_its_memory() -> None:
    calls = []
    result = idle_rss("self", lambda: calls.append(1) or True, settle_seconds=0, samples=2)
    assert calls == [1] and result["malloc_trim"] is True
    assert len(result["rss_mib_samples"]) == 2 and result["rss_mib_median"] > 10


GLIBC = platform.libc_ver()[0] == "glibc"


def test_server_process_serves_seeds_grows_and_reports_its_own_memory(tmp_path: Path) -> None:
    """Act-CI in its own process: the harness drives it over the control pipe and reads its RSS."""
    from scripts.ui_bench.process import ServerProcess

    # A factory that prints to stdout must not break the control pipe.
    factory = tmp_path / "noisy.py"
    factory.write_text(
        "from act_ci.app import create_app\n"
        "def make(settings):\n    print('hello from the factory')\n    return create_app(settings)\n",
        encoding="utf-8",
    )
    build = spa_build.write_build(tmp_path / "dist")
    server = ServerProcess(app_factory=f"{factory}:make", runs=20, grow_chars=512,
                           grow_interval=0.2, keep=[r"^/admin/api/runs/[^/]+$"], build=build)
    try:
        assert server.pid != os.getpid() and server.counts["runs"] == 20
        # It serves the build it was given.
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
        conn.request("GET", "/runs", headers={"Accept": "text/html"})
        page = conn.getresponse()
        assert page.status == 200 and INDEX_MARKER in page.read().decode()
        conn.close()
        assert server.ids["live_run"] and len(server.live_steps) == 2
        since = server.timing.now()
        for path in ("/healthz", f"/admin/api/runs/{server.ids['live_run']}"):
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            assert resp.status == 200, path
        [record] = server.timing.matching([r"^/admin/api/runs/", r"^/healthz$"], since)
        assert record.path.startswith("/admin/api/runs/") and record.body_bytes == len(body)
        assert record.server_ms > 0

        with pytest.raises(RuntimeError, match="unknown command"):
            server.call("nonsense")
        step = server.live_steps[1]
        before = server.step_chars(step)  # still usable after an error
        server.top_up(step, before + 10_000)
        assert server.step_chars(step) >= before + 10_000
        server.grower_start()
        time.sleep(0.7)
        server.grower_stop()
        assert server.appended_chars > 0

        rss = idle_rss(server.pid, server.collect, settle_seconds=0, samples=1)
        assert rss["malloc_trim"] is GLIBC and rss["rss_mib_median"] > 10
        data_dir = Path(server._tmp.name)
        assert data_dir.is_dir()
    finally:
        server.stop()
    assert server._proc.returncode == 0
    assert not data_dir.exists()


def test_server_process_exits_when_the_harness_goes_away() -> None:
    from scripts.ui_bench.process import ServerProcess

    server = ServerProcess(app_factory="act_ci.app:create_app", runs=20, grow_chars=512,
                           grow_interval=1, keep=[])
    try:
        server._proc.stdin.close()
        assert server._proc.wait(timeout=30) == 0
    finally:
        server.kill()


def test_server_process_reports_a_factory_that_fails(tmp_path: Path) -> None:
    from scripts.ui_bench.process import ServerProcess

    factory = tmp_path / "broken.py"
    factory.write_text("def make(settings):\n    raise RuntimeError('no app today')\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="no app today"):
        ServerProcess(app_factory=f"{factory}:make", runs=20, grow_chars=512, grow_interval=1, keep=[])


def test_cli_measures_react_against_the_jinja_baseline_by_default() -> None:
    args = parse_args([])
    assert args.ui == "react" and args.baseline == BASELINE_FILE and args.build is None
    assert parse_args(["--baseline", "none"]).baseline is None
    with pytest.raises(SystemExit):
        parse_args(["--ui", "jinja"])  # the Jinja pages can't be measured any more
