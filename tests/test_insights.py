"""Level 1 tests for ACT-10: suggested RAM limits and the Impact page."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from act_ci import insights
from act_ci.admin_auth import CSRF_HEADER
from act_ci.app import create_app
from act_ci.cgroup_ctl import MEASUREMENT_SOURCE_CGROUP_V2
from act_ci.config import load_settings
from act_ci.db import Database
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.spa_build import serve_fake_build

MIB = 1024 * 1024
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
WF = ".github/workflows/ci.yml"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _app(tmp_path: Path, *, slots: int = 1, budgets: bool = True):
    hosts = tuple(f"unix:///nonexistent/dind-{i}.sock" for i in range(slots))
    settings = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        check_live_host_ram=False,
        metrics_sample_interval_seconds=0.0,
        docker_host=hosts[0],
        docker_hosts=hosts,
        ram_budget_mb=8192 if budgets else None,
        cpu_budget=4.0 if budgets else None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
    )
    app = create_app(settings)
    svc = app.state.service
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    other = svc.create_repo_admin(
        name="other", git_url="https://github.com/example/other.git", credential_type="none"
    )
    return app, repo, other


def _run(
    app,
    *,
    repo: str = "app",
    workflow: str | None = WF,
    event: str | None = None,
    status: str = "passed",
    peak_mb: int | None = 1000,
    source: str = MEASUREMENT_SOURCE_CGROUP_V2,
    oom: bool = False,
    overlay: bool = False,
    replacement: bool = False,
    created: datetime | None = None,
    wait_s: float = 0.0,
    run_s: float = 60.0,
    jobs: list[tuple[str, float, float, str]] | None = None,
    requested_ram_mb: int | None = None,
    replaced_by: str | None = None,
) -> str:
    svc = app.state.service
    db: Database = app.state.db
    req = TriggerRunRequest(
        repo=repo,
        ref="main",
        workflow=workflow,
        event=event,
        overlay={"x.txt": "x"} if overlay else None,
        replacement_workflow="name: X\non: [push]\njobs: {}\n" if replacement else None,
    )
    run_id = svc.trigger_run(ADMIN_PRINCIPAL, req).id
    created = created or NOW - timedelta(hours=1)
    started = created + timedelta(seconds=wait_s)
    finished = started + timedelta(seconds=run_s)
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET status = ?, created_at = ?, started_at = ?, finished_at = ?, "
            "replaced_by_run_id = ? WHERE id = ?",
            (
                status,
                _iso(created),
                _iso(started) if status != "queued" else None,
                _iso(finished) if status not in ("queued", "running") else None,
                replaced_by,
                run_id,
            ),
        )
        for job_id, start_off, end_off, st in jobs or []:
            conn.execute(
                "INSERT INTO run_steps (run_id, seq, job_id, job_name, step_id, step_name, status, "
                "started_at, finished_at) VALUES (?, (SELECT COALESCE(MAX(seq),0)+1 FROM run_steps "
                "WHERE run_id = ?), ?, ?, '1', 'step', ?, ?, ?)",
                (
                    run_id,
                    run_id,
                    job_id,
                    job_id,
                    st,
                    _iso(started + timedelta(seconds=start_off)),
                    _iso(started + timedelta(seconds=end_off)) if st != "running" else None,
                ),
            )
    db.upsert_run_resources(
        run_id,
        peak_ram_bytes=peak_mb * MIB if peak_mb is not None else None,
        measurement_source=source,
        oom_killed=oom,
        requested_ram_mb=requested_ram_mb,
    )
    return run_id


# ---- Suggested limits ----


def test_suggestion_needs_ten_comparable_measured_runs_and_adds_30_percent(tmp_path: Path) -> None:
    app, repo, _ = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    for i in range(9):
        _run(app, peak_mb=1000 + i * 100)  # highest: 1800 MB
    # None of these count as comparable measurements.
    _run(app, peak_mb=5000, source="sampled_docker_stats")
    _run(app, peak_mb=5000, overlay=True)
    _run(app, peak_mb=5000, replacement=True)
    _run(app, peak_mb=5000, status="cancelled")
    _run(app, peak_mb=5000, status="timed_out")
    _run(app, peak_mb=5000, event="pull_request")
    _run(app, peak_mb=5000, oom=True, requested_ram_mb=1500)
    _run(app, repo="other", peak_mb=5000)

    by_key = {(s["workflow"], s["event"]): s for s in insights.ram_suggestions(db, svc.settings, repo)}
    main = by_key[(WF, "push")]
    assert main["runs"] == 9 and main["ready"] is False and main["runs_needed"] == 1
    assert main["suggested_ram_mb"] is None
    assert main["oom_runs"] == 1 and main["oom_max_limit_mb"] == 1500
    assert by_key[(WF, "pull_request")]["runs"] == 1

    _run(app, event="push", peak_mb=1200)  # event "push" groups with runs that named none
    main = {
        (s["workflow"], s["event"]): s for s in insights.ram_suggestions(db, svc.settings, repo)
    }[(WF, "push")]
    assert main["runs"] == 10 and main["ready"] is True
    assert main["peak_mb"] == 1800
    assert main["suggested_ram_mb"] == 2340  # 1800 MB + 30%
    assert main["current_ram_mb"] == 4096 and main["current_source"] == "default"
    # The out-of-memory run's limit (1500 MB) is below the suggestion, so no warning.
    assert main["oom_warning"] is False
    assert insights.suggest_ram_mb(1) == 64


def test_out_of_memory_at_or_above_the_suggestion_warns(tmp_path: Path) -> None:
    app, repo, _ = _app(tmp_path)
    for _ in range(10):
        _run(app, workflow=None, peak_mb=1000)
    _run(app, workflow=None, oom=True, requested_ram_mb=2048, peak_mb=2048)
    (sg,) = insights.ram_suggestions(app.state.db, app.state.service.settings, repo)
    assert sg["workflow"] is None and sg["target"] == "repo"
    assert sg["suggested_ram_mb"] == 1300
    assert sg["peak_mb"] == 1000  # the out-of-memory peak is not used
    assert sg["oom_warning"] is True


def test_accepting_a_suggestion_is_manual_and_keeps_the_cpu_limit(tmp_path: Path) -> None:
    app, repo, _ = _app(tmp_path)
    db = app.state.db
    app.state.service.set_workflow_resource_limit_admin(repo["id"], WF, ram_mb=4096, cpus=1.5)
    for _ in range(10):
        _run(app, peak_mb=2000)
    serve_fake_build(app, tmp_path / "spa")
    limits_url = f"/admin/api/repos/{repo['id']}/limits"
    with TestClient(app) as client:
        assert client.get(f"/repos/{repo['id']}/limits").status_code == 200  # the app's page
        shown = client.get(limits_url).json()
        assert [(sg["workflow"], sg["suggested_ram_mb"], sg["ready"], sg["same_as_current"])
                for sg in shown["suggestions"]] == [(WF, 2600, True, False)]
        # Showing a suggestion changes nothing.
        assert db.get_workflow_resource_limit(repo["id"], WF)["ram_mb"] == 4096
        csrf = {CSRF_HEADER: client.get("/admin/api/session").json()["csrf_token"]}
        r = client.post(f"{limits_url}/accept", json={"workflow": WF, "ram_mb": 2600}, headers=csrf)
        assert r.status_code == 200, r.text
        row = db.get_workflow_resource_limit(repo["id"], WF)
        assert row["ram_mb"] == 2600 and row["cpus"] == 1.5
        assert r.json()["suggestions"][0]["same_as_current"] is True  # "Already set"

        # A suggestion over the budget can't be saved.
        r = client.post(f"{limits_url}/accept", json={"workflow": "", "ram_mb": 9000}, headers=csrf)
        assert r.status_code == 422
        assert db.get_repo_by_id(repo["id"])["default_ram_mb"] is None


# ---- Impact ----


def test_impact_wait_times_capacity_and_replaced_runs(tmp_path: Path) -> None:
    app, _, _ = _app(tmp_path, slots=1)
    base = NOW - timedelta(hours=5)
    # Two runs overlap for 30 minutes on one slot: run A 0-60 min, run B 30-90 min.
    _run(app, created=base, wait_s=0, run_s=3600)
    _run(app, created=base + timedelta(minutes=10), wait_s=1200, run_s=3600)
    replaced = _run(app, created=base, wait_s=30, run_s=10, status="cancelled", replaced_by="run_x")
    assert replaced
    # Outside the 7-day window.
    _run(app, created=NOW - timedelta(days=20), wait_s=999, run_s=60, replaced_by="run_y")

    s = insights.impact_summary(
        app.state.db, app.state.service.settings, days=7, slot_count=1, now=NOW
    )
    assert s["waits"]["runs"] == 3
    assert s["waits"]["max_seconds"] == 1200
    assert s["waits"]["waited_over_minute"] == 1
    assert s["waits"]["median_seconds"] == 30
    # One slot: busy whenever at least one run is running (0-90 min, plus the 10 s run).
    assert s["full_capacity_seconds"] == 90 * 60
    assert s["waiting_seconds"] == 1200 + 30
    assert s["replaced_runs"] == 1

    two = insights.impact_summary(
        app.state.db, app.state.service.settings, days=7, slot_count=2, now=NOW
    )
    # Runs A and B overlap for 30 min, and the replaced run overlaps A for 10 s.
    assert two["full_capacity_seconds"] == 30 * 60 + 10
    assert two["reused_runs"] == 0


def test_impact_counts_runs_that_reused_a_result(tmp_path: Path) -> None:
    # ACT-10 with ACT-8: reused runs are passes that link to the run they reused.
    app, _, _ = _app(tmp_path, slots=1)
    original = _run(app, created=NOW - timedelta(hours=3))
    reused = _run(app, created=NOW - timedelta(hours=2), run_s=2)
    old = _run(app, created=NOW - timedelta(days=20), run_s=2)
    for run_id in (reused, old):
        app.state.db.set_run_reused_from(run_id, original)
    s = insights.impact_summary(
        app.state.db, app.state.service.settings, days=7, slot_count=1, now=NOW
    )
    assert s["reused_runs"] == 1
    # The page shows the same count (it uses the real time, so compare with that).
    expected = insights.impact_summary(
        app.state.db, app.state.service.settings, days=365, slot_count=1
    )["reused_runs"]
    with TestClient(app) as client:
        shown = client.get("/admin/api/impact?days=365").json()
    assert shown["reused_runs"] == expected and expected >= 1


def test_cost_counts_only_completed_jobs_of_chosen_repos_rounded_up(tmp_path: Path) -> None:
    app, repo, other = _app(tmp_path)
    db = app.state.db
    # 61 s -> 2 min, 5 s -> 1 min, 120 s -> 2 min. The system job doesn't count.
    _run(
        app,
        jobs=[
            ("build", 0, 61, "passed"),
            ("lint", 0, 5, "passed"),
            ("test", 0, 120, "failed"),
            ("__system__", 0, 600, "passed"),
        ],
    )
    # Not completed work: cancelled or timed-out runs, and unfinished or cancelled jobs.
    _run(app, status="cancelled", jobs=[("build", 0, 600, "passed")])
    _run(app, status="timed_out", jobs=[("build", 0, 600, "passed")])
    _run(app, status="failed", jobs=[("build", 0, 600, "cancelled"), ("ok", 0, 30, "passed")])
    _run(app, repo="other", jobs=[("build", 0, 600, "passed")])

    since = (NOW - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    off = insights.estimated_cost_avoided(db, since_iso=since)
    assert off["configured"] is False and off["minutes"] == 0

    insights.save_impact_settings(db, rate_per_minute=0.008, repo_ids=[repo["id"], 99999])
    cost = insights.estimated_cost_avoided(db, since_iso=since)
    assert cost["configured"] is True
    assert cost["repo_ids"] == [repo["id"]]
    assert cost["jobs"] == 4 and cost["runs"] == 2
    assert cost["minutes"] == 2 + 1 + 2 + 1
    assert abs(cost["cost"] - 6 * 0.008) < 1e-9

    insights.save_impact_settings(db, rate_per_minute=0.008, repo_ids=[repo["id"], other["id"]])
    assert insights.estimated_cost_avoided(db, since_iso=since)["minutes"] == 16


def test_impact_settings_save_through_the_admin_api(tmp_path: Path) -> None:
    app, repo, _ = _app(tmp_path)
    serve_fake_build(app, tmp_path / "spa")
    _run(app, created=datetime.now(timezone.utc) - timedelta(hours=1), jobs=[("build", 0, 90, "passed")])
    with TestClient(app) as client:
        assert client.get("/impact").status_code == 200  # the app's page
        shown = client.get("/admin/api/impact").json()
        assert shown["cost"]["configured"] is False and shown["cost"]["cost"] is None
        assert {"id": repo["id"], "name": "app"} in shown["repos"]
        csrf = {CSRF_HEADER: client.get("/admin/api/session").json()["csrf_token"]}

        bad = client.put(
            "/admin/api/impact/settings",
            json={"rate_per_minute": "-1", "repo_ids": [repo["id"]]},
            headers=csrf,
        )
        assert bad.status_code == 422
        assert insights.get_impact_settings(app.state.db)["rate_per_minute"] is None

        ok = client.put(
            "/admin/api/impact/settings?days=7",
            json={"rate_per_minute": "$0.008", "repo_ids": [repo["id"]]},
            headers=csrf,
        )
        assert ok.status_code == 200, ok.text
        cost = client.get("/admin/api/impact?days=7").json()["cost"]
        assert ok.json()["cost"] == cost
        # 90 s -> 2 min x $0.008
        assert cost["configured"] is True and cost["rate_per_minute"] == 0.008
        assert (cost["minutes"], cost["jobs"], cost["runs"]) == (2, 1, 1)
        assert abs(cost["cost"] - 0.016) < 1e-9

        # Without a CSRF token nothing changes.
        refused = client.put("/admin/api/impact/settings", json={"rate_per_minute": "5"})
        assert refused.status_code == 403 and refused.json()["code"] == "csrf_invalid"
        assert insights.get_impact_settings(app.state.db)["rate_per_minute"] == 0.008


def test_migration_11_adds_impact_tables_to_an_old_database(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    db = Database(db_path)
    with db.connection(write=True) as conn:
        conn.execute("DROP TABLE impact_repos")
        conn.execute("DROP TABLE impact_settings")
        conn.execute("DELETE FROM schema_migrations WHERE version = 11")
    db2 = Database(db_path)
    with db2.connection() as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = 11").fetchone()
    assert insights.get_impact_settings(db2) == {"rate_per_minute": None, "repo_ids": []}
