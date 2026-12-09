"""Level 1 tests for scheduled runs (ACT-39), with an injectable clock."""

from __future__ import annotations

import asyncio
import dataclasses
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import schedules
from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.cron import CronError, CronExpression, parse_schedule
from act_ci.db import Database
from act_ci.models import ValidationApiError
from act_ci.schedules import ScheduleRunner
from act_ci.ui_routes import ADMIN_PRINCIPAL

UTC = timezone.utc
# Monday 2 March 2026, 10:00 UTC
T0 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)


def _dt(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ---- Cron parser ----


@pytest.mark.parametrize(
    ("expr", "after", "expected"),
    [
        ("0 3 * * *", _dt(2026, 3, 2, 10, 0), _dt(2026, 3, 3, 3, 0)),
        ("0 3 * * *", _dt(2026, 3, 2, 2, 59, 59), _dt(2026, 3, 2, 3, 0)),
        ("0 3 * * *", _dt(2026, 3, 2, 3, 0), _dt(2026, 3, 3, 3, 0)),  # strictly after
        ("*/15 * * * *", _dt(2026, 3, 2, 10, 7), _dt(2026, 3, 2, 10, 15)),
        ("30 1 * * 1-5", _dt(2026, 3, 6, 2, 0), _dt(2026, 3, 9, 1, 30)),  # Fri -> Mon
        ("30 1 * * MON-FRI", _dt(2026, 3, 6, 2, 0), _dt(2026, 3, 9, 1, 30)),
        ("0 0 * * 7", _dt(2026, 3, 2, 0, 0), _dt(2026, 3, 8, 0, 0)),  # 7 is Sunday
        ("0 0 1 JAN *", _dt(2026, 3, 2, 0, 0), _dt(2027, 1, 1, 0, 0)),
        ("0 0 29 2 *", _dt(2026, 3, 2, 0, 0), _dt(2028, 2, 29, 0, 0)),
        ("0 0 31 * *", _dt(2026, 4, 1, 0, 0), _dt(2026, 5, 31, 0, 0)),
        # Day of month and day of week both set: either matches (classic cron).
        ("0 12 15 * 5", _dt(2026, 3, 2, 0, 0), _dt(2026, 3, 6, 12, 0)),
        ("0 12 15 * 5", _dt(2026, 3, 13, 13, 0), _dt(2026, 3, 15, 12, 0)),
        # A star-prefixed field doesn't count as set.
        ("0 12 */1 * 5", _dt(2026, 3, 2, 0, 0), _dt(2026, 3, 6, 12, 0)),
        ("5/20 * * * *", _dt(2026, 3, 2, 10, 6), _dt(2026, 3, 2, 10, 25)),
        ("0 22-23,2 * * *", _dt(2026, 3, 2, 23, 0), _dt(2026, 3, 3, 2, 0)),
        ("@daily", _dt(2026, 12, 31, 12, 0), _dt(2027, 1, 1, 0, 0)),
        ("@weekly", _dt(2026, 3, 2, 0, 0), _dt(2026, 3, 8, 0, 0)),
        ("@hourly", _dt(2026, 3, 2, 10, 0), _dt(2026, 3, 2, 11, 0)),
    ],
)
def test_next_run_times(expr: str, after: datetime, expected: datetime) -> None:
    cron = parse_schedule(expr, min_gap_minutes=10)
    assert cron.next_after(after) == expected


def test_naive_and_other_timezones_are_read_as_utc_instants() -> None:
    cron = CronExpression.parse("0 3 * * *")
    assert cron.next_after(datetime(2026, 3, 2, 2, 0)) == _dt(2026, 3, 2, 3, 0)
    plus_two = timezone(timedelta(hours=2))
    # 04:30 at +02:00 is 02:30 UTC
    assert cron.next_after(datetime(2026, 3, 2, 4, 30, tzinfo=plus_two)) == _dt(2026, 3, 2, 3, 0)


@pytest.mark.parametrize(
    ("expr", "message"),
    [
        ("", "Enter a cron expression"),
        ("0 3 * *", "Use 5 fields"),
        ("0 3 * * * *", "Use 5 fields"),
        ("60 3 * * *", "minute: 60 is out of range 0-59"),
        ("0 24 * * *", "hour: 24 is out of range 0-23"),
        ("0 0 0 * *", "day of month: 0 is out of range 1-31"),
        ("0 0 * 13 *", "month: 13 is out of range 1-12"),
        ("0 0 * * 8", "day of week: 8 is out of range 0-7"),
        ("0 0 * * FOO", "day of week: 'FOO' isn't a number"),
        ("x 0 * * *", "minute: 'x' isn't a number"),
        ("0 5-3 * * *", "hour: range 5-3 goes backwards"),
        ("*/0 * * * *", "step '0' must be a whole number from 1"),
        ("*/x * * * *", "step 'x' must be a whole number from 1"),
        ("0,,5 * * * *", "minute: empty item"),
        ("@reboot", "Unknown shortcut"),
        ("0 0 30 2 *", "never runs"),
        ("0 0 31 4,6,9,11 *", "never runs"),
        ("0 " * 60, "can't be longer than 100 characters"),
    ],
)
def test_invalid_cron_is_rejected_with_a_clear_message(expr: str, message: str) -> None:
    with pytest.raises(CronError) as exc:
        parse_schedule(expr, min_gap_minutes=10)
    assert message in str(exc.value)


@pytest.mark.parametrize(
    ("expr", "gap"),
    [
        ("* * * * *", 1),
        ("*/5 * * * *", 5),
        ("0,5 * * * *", 5),
        ("0-9/3 1 * * *", 3),
        # 23:55 then 00:00 the next day
        ("0,55 0,23 * * *", 5),
        ("58 23 * * *", None),
    ],
)
def test_shortest_gap(expr: str, gap: int | None) -> None:
    assert CronExpression.parse(expr).shortest_gap_minutes() == gap


def test_minimum_interval_is_enforced() -> None:
    for expr in ("*/5 * * * *", "0,5 * * * *", "0,55 0,23 * * *", "* * * * *"):
        with pytest.raises(CronError) as exc:
            parse_schedule(expr, min_gap_minutes=10)
        assert "at least 10 minutes apart" in str(exc.value)
    for expr in ("*/10 * * * *", "0,10,20 * * * *", "55 23 * * 1", "0,55 0,23 * * 1"):
        parse_schedule(expr, min_gap_minutes=10)  # 23:55 Monday, then 00:00 a week later


# ---- Firing, persistence, catch-up, overlap, drain ----


def _settings(tmp_path: Path) -> Settings:
    return dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        check_live_host_ram=False,
        docker_binary="nonexistent-docker-cli",
    )


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _app(tmp_path: Path):
    app = create_app(_settings(tmp_path))
    svc = app.state.service
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    return app, svc, int(repo["id"])


def _runs(svc) -> list[dict]:
    return svc.db.list_runs(limit=100)


def test_schedule_fires_through_the_normal_run_path(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    clock = Clock(T0)
    runner = ScheduleRunner(svc, clock=clock)
    row = schedules.create_schedule_admin(
        svc, repo_id, cron="0 3 * * *", ref=" main ", workflow=".github/workflows/ci.yml",
        event="schedule", now=clock(),
    )
    assert row["next_run_at"] == "2026-03-03T03:00:00.000000Z"
    assert row["ref"] == "main"

    clock.now = _dt(2026, 3, 3, 2, 59)
    assert runner.tick() == []
    assert _runs(svc) == []

    clock.now = _dt(2026, 3, 3, 3, 0, 20)
    [result] = runner.tick()
    assert result["result"] == "started"
    run = svc.db.get_run(result["run_id"])
    assert run["status"] == "queued"
    assert run["requested_ref"] == "main"
    assert run["workflow_path"] == ".github/workflows/ci.yml"
    assert run["event_name"] == "schedule"
    assert run["triggered_by"] == f"schedule #{row['id']}"
    assert run["schedule_id"] == row["id"]
    assert run["skip_reuse"] == 1  # a schedule always runs
    assert run["token_id"] is None

    view = svc.get_run_status(ADMIN_PRINCIPAL, run["id"])
    assert view.schedule_id == row["id"] and view.triggered_by == f"schedule #{row['id']}"

    after = schedules.get_schedule(svc, row["id"])
    assert after["next_run_at"] == "2026-03-04T03:00:00.000000Z"
    assert after["last_run_at"] == "2026-03-03T03:00:20.000000Z"
    assert after["last_run_id"] == run["id"]
    assert after["last_result"] == f"Started {run['id']}"
    # Firing again at the same time does nothing.
    assert runner.tick() == []


def test_schedules_survive_a_restart(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    row = schedules.create_schedule_admin(svc, repo_id, cron="0 3 * * *", ref="main", now=T0)

    restarted = create_app(_settings(tmp_path))
    svc2 = restarted.state.service
    [kept] = schedules.list_schedule_rows(svc2)
    assert kept["id"] == row["id"] and kept["next_run_at"] == row["next_run_at"]

    runner = ScheduleRunner(svc2, clock=Clock(_dt(2026, 3, 3, 3, 0)))
    [result] = runner.tick()
    assert result["result"] == "started"
    assert schedules.get_schedule(svc2, row["id"])["next_run_at"] == "2026-03-04T03:00:00.000000Z"


def test_downtime_starts_at_most_one_catch_up_run(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    row = schedules.create_schedule_admin(svc, repo_id, cron="0 * * * *", ref="main", now=T0)

    # Off for five days: 120 hourly times were missed.
    clock = Clock(_dt(2026, 3, 7, 10, 30))
    runner = ScheduleRunner(svc, clock=clock)
    results = runner.tick()
    assert [r["result"] for r in results] == ["started"]
    assert len(_runs(svc)) == 1
    assert schedules.get_schedule(svc, row["id"])["next_run_at"] == "2026-03-07T11:00:00.000000Z"
    assert runner.tick() == []
    assert len(_runs(svc)) == 1


def test_no_new_run_while_the_previous_one_is_queued_or_running(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    row = schedules.create_schedule_admin(svc, repo_id, cron="*/10 * * * *", ref="main", now=T0)
    clock = Clock(_dt(2026, 3, 2, 10, 10))
    runner = ScheduleRunner(svc, clock=clock)
    [first] = runner.tick()
    run_id = first["run_id"]

    # Still queued: skipped, and the time moves on (no pile-up).
    clock.now = _dt(2026, 3, 2, 10, 20)
    [skip] = runner.tick()
    assert skip == {"schedule_id": row["id"], "result": "skipped", "run_id": run_id}
    sched = schedules.get_schedule(svc, row["id"])
    assert sched["next_run_at"] == "2026-03-02T10:30:00.000000Z"
    assert sched["last_result"].startswith("Skipped at 2026-03-02T10:20Z")
    assert sched["last_run_id"] == run_id  # still the run that's busy

    # Running: still skipped.
    claimed = app.state.worker._claim_next(["slot-0"])
    assert claimed["id"] == run_id
    clock.now = _dt(2026, 3, 2, 10, 30)
    assert runner.tick()[0]["result"] == "skipped"
    assert len(_runs(svc)) == 1

    # Finished: the next time starts a new run.
    svc.db.finish_run(run_id, status="passed", exit_code=0)
    clock.now = _dt(2026, 3, 2, 10, 40)
    [again] = runner.tick()
    assert again["result"] == "started" and again["run_id"] != run_id
    assert len(_runs(svc)) == 2


def test_drain_mode_holds_schedules_until_it_ends(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    row = schedules.create_schedule_admin(svc, repo_id, cron="0 * * * *", ref="main", now=T0)
    svc.set_drain_mode(ADMIN_PRINCIPAL, True)
    clock = Clock(_dt(2026, 3, 2, 13, 5))
    runner = ScheduleRunner(svc, clock=clock)
    assert runner.tick() == []
    assert _runs(svc) == []
    held = schedules.get_schedule(svc, row["id"])
    assert held["next_run_at"] == "2026-03-02T11:00:00.000000Z"  # not moved, not skipped
    assert held["last_result"] is None

    svc.set_drain_mode(ADMIN_PRINCIPAL, False)
    [result] = runner.tick()
    assert result["result"] == "started"
    assert len(_runs(svc)) == 1  # one run for the three missed hours
    assert schedules.get_schedule(svc, row["id"])["next_run_at"] == "2026-03-02T14:00:00.000000Z"


def test_identical_queued_run_is_joined_not_duplicated(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    svc.set_repo_branch_rules_admin(repo_id, cancel_outdated_branches=True, default_branch="main")
    from act_ci.models import TriggerRunRequest

    existing = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main", reuse=False)
    )
    row = schedules.create_schedule_admin(svc, repo_id, cron="0 * * * *", ref="main", now=T0)
    runner = ScheduleRunner(svc, clock=Clock(_dt(2026, 3, 2, 11, 0)))
    [result] = runner.tick()
    assert result == {"schedule_id": row["id"], "result": "merged", "run_id": existing.id}
    assert len(_runs(svc)) == 1
    assert svc.db.get_run(existing.id)["schedule_id"] is None  # not started by the schedule
    sched = schedules.get_schedule(svc, row["id"])
    assert sched["last_run_id"] == existing.id
    assert sched["last_result"] == f"Joined the identical queued run {existing.id}"
    # That run is still queued, so the next time is skipped.
    runner.clock = Clock(_dt(2026, 3, 2, 12, 0))
    assert runner.tick()[0]["result"] == "skipped"


def test_a_run_that_cant_start_is_recorded_and_not_retried_every_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, svc, repo_id = _app(tmp_path)
    row = schedules.create_schedule_admin(svc, repo_id, cron="0 * * * *", ref="main", now=T0)

    def refuse(principal, req):
        raise ValidationApiError("RAM limit is above the server budget")

    monkeypatch.setattr(svc, "trigger_run", refuse)
    runner = ScheduleRunner(svc, clock=Clock(_dt(2026, 3, 2, 11, 0)))
    [result] = runner.tick()
    assert result["result"] == "error"
    sched = schedules.get_schedule(svc, row["id"])
    assert sched["last_result"] == (
        "Not started at 2026-03-02T11:00Z: RAM limit is above the server budget"
    )
    assert sched["next_run_at"] == "2026-03-02T12:00:00.000000Z"
    assert runner.tick() == []


def test_disabled_schedules_dont_fire_and_reenabling_starts_from_now(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    row = schedules.create_schedule_admin(
        svc, repo_id, cron="0 3 * * *", ref="main", enabled=False, now=T0
    )
    assert row["next_run_at"] is None
    runner = ScheduleRunner(svc, clock=Clock(_dt(2026, 3, 10, 0, 0)))
    assert runner.tick() == []
    row = schedules.update_schedule_admin(
        svc, repo_id, row["id"], cron="0 3 * * *", ref="main", enabled=True,
        now=_dt(2026, 3, 10, 0, 0),
    )
    assert row["next_run_at"] == "2026-03-10T03:00:00.000000Z"
    assert runner.tick() == []  # no catch-up for the days it was off


def test_invalid_input_is_rejected(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    cases = [
        ({"cron": "*/5 * * * *", "ref": "main"}, "at least 10 minutes apart"),
        ({"cron": "0 25 * * *", "ref": "main"}, "hour: 25 is out of range"),
        ({"cron": "0 3 * * *", "ref": ""}, "Enter a branch"),
        ({"cron": "0 3 * * *", "ref": "-x"}, "Invalid git ref"),
        ({"cron": "0 3 * * *", "ref": "main..x"}, "Invalid git ref"),
        ({"cron": "0 3 * * *", "ref": "main", "workflow": "../x.yml"}, "Path traversal"),
        ({"cron": "0 3 * * *", "ref": "main", "event": "bad event"}, "Invalid event name"),
    ]
    for kwargs, message in cases:
        with pytest.raises(ValidationApiError) as exc:
            schedules.create_schedule_admin(svc, repo_id, **kwargs)
        assert message in exc.value.detail, (kwargs, exc.value.detail)
    assert schedules.list_schedule_rows(svc) == []


def test_schedules_per_repository_are_limited(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    for i in range(schedules.MAX_SCHEDULES_PER_REPO):
        schedules.create_schedule_admin(svc, repo_id, cron=f"{i} 3 * * *", ref="main")
    with pytest.raises(ValidationApiError) as exc:
        schedules.create_schedule_admin(svc, repo_id, cron="30 4 * * *", ref="main")
    assert "at most" in exc.value.detail


def test_deleting_a_repository_removes_its_schedules(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    other = svc.create_repo_admin(
        name="other", git_url="https://github.com/example/other.git", credential_type="none"
    )
    schedules.create_schedule_admin(svc, repo_id, cron="0 3 * * *", ref="main")
    keep = schedules.create_schedule_admin(svc, int(other["id"]), cron="0 3 * * *", ref="main")
    assert svc.delete_repo_admin(repo_id)
    assert [r["id"] for r in schedules.list_schedule_rows(svc)] == [keep["id"]]


def test_background_task_checks_on_the_event_loop(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    schedules.create_schedule_admin(svc, repo_id, cron="0 3 * * *", ref="main", now=T0)
    runner = ScheduleRunner(svc, clock=Clock(_dt(2026, 3, 3, 3, 0)), check_seconds=0.01)

    async def scenario() -> None:
        await runner.start()
        for _ in range(200):
            if _runs(svc):
                break
            await asyncio.sleep(0.01)
        await runner.stop()

    asyncio.run(scenario())
    assert len(_runs(svc)) == 1


def test_migration_adds_schedule_column_to_old_databases(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    Database(path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE runs DROP COLUMN schedule_id")
    conn.execute("DELETE FROM schema_migrations WHERE version = 20")
    conn.commit()
    conn.close()
    Database(path)
    conn = sqlite3.connect(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    assert "schedule_id" in cols
    assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = 20").fetchone()
    conn.close()


# ---- Admin UI, API and MCP ----


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m
    return m.group(1)


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_admin_ui_adds_changes_and_removes_schedules(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    page_url = f"/repos/{repo_id}/schedules"
    with TestClient(app) as client:
        repos_page = client.get("/repos")
        assert f'href="{page_url}"' in repos_page.text

        page = client.get(page_url)
        assert page.status_code == 200
        assert "No schedules yet." in page.text and "UTC" in page.text
        token = _csrf(page.text)

        # CSRF is required.
        assert client.post(page_url, data={"cron": "0 3 * * *", "ref": "main"}).status_code == 403
        assert schedules.list_schedule_rows(svc) == []

        resp = client.post(
            page_url,
            data={"csrf_token": token, "cron": "*/5 * * * *", "ref": "main", "enabled": "1"},
            follow_redirects=False,
        )
        assert resp.status_code == 303 and "error=" in resp.headers["location"]
        shown = client.get(resp.headers["location"]).text
        assert "at least 10 minutes apart" in shown and "Nothing was changed." in shown
        assert schedules.list_schedule_rows(svc) == []

        resp = client.post(
            page_url,
            data={
                "csrf_token": token, "cron": "0 3 * * *", "ref": "main",
                "workflow": ".github/workflows/nightly.yml", "enabled": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303 and "flash=Schedule+added" in resp.headers["location"]
        [row] = schedules.list_schedule_rows(svc)
        assert row["enabled"] == 1 and row["workflow_path"] == ".github/workflows/nightly.yml"
        page = client.get(page_url).text
        assert "0 3 * * *" in page and "nightly.yml" in page and " UTC" in page

        edit_url = f"{page_url}/{row['id']}/edit"
        assert client.post(edit_url, data={"cron": "0 4 * * *", "ref": "main"}).status_code == 403
        resp = client.post(
            edit_url,
            data={"csrf_token": token, "cron": "15 4 * * 1", "ref": "release", "workflow": ""},
            follow_redirects=False,
        )
        assert resp.status_code == 303 and "flash=Schedule+saved" in resp.headers["location"]
        row = schedules.get_schedule(svc, row["id"])
        assert (row["cron"], row["ref"], row["workflow_path"], row["enabled"]) == (
            "15 4 * * 1", "release", None, 0
        )
        assert row["next_run_at"] is None

        # A schedule can't be changed through another repository's page.
        other = svc.create_repo_admin(
            name="other", git_url="https://github.com/example/other.git", credential_type="none"
        )
        resp = client.post(
            f"/repos/{other['id']}/schedules/{row['id']}/delete",
            data={"csrf_token": token},
            follow_redirects=False,
        )
        assert "error=" in resp.headers["location"]
        assert schedules.get_schedule(svc, row["id"]) is not None

        delete_url = f"{page_url}/{row['id']}/delete"
        assert client.post(delete_url, data={}).status_code == 403
        resp = client.post(delete_url, data={"csrf_token": token}, follow_redirects=False)
        assert resp.status_code == 303 and "flash=Schedule+removed" in resp.headers["location"]
        assert schedules.list_schedule_rows(svc) == []

        # Bearer tokens can't use the admin pages.
        _, op = svc.create_token(name="agent", role="operator")
        assert client.post(
            page_url, headers=_h(op), data={"cron": "0 3 * * *", "ref": "main"}
        ).status_code == 403


def test_scheduled_runs_are_marked_in_the_runs_ui(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    row = schedules.create_schedule_admin(svc, repo_id, cron="0 3 * * *", ref="main", now=T0)
    [result] = ScheduleRunner(svc, clock=Clock(_dt(2026, 3, 3, 3, 0))).tick()
    with TestClient(app) as client:
        assert f"schedule #{row['id']}" in client.get("/runs").text
        assert f"schedule #{row['id']}" in client.get(f"/runs/{result['run_id']}").text
        page = client.get(f"/repos/{repo_id}/schedules").text
        assert f'href="/runs/{result["run_id"]}"' in page


def test_api_and_mcp_list_schedules_for_operators_only(tmp_path: Path) -> None:
    app, svc, repo_id = _app(tmp_path)
    row = schedules.create_schedule_admin(svc, repo_id, cron="0 3 * * *", ref="main", now=T0)
    _, op = svc.create_token(name="agent", role="operator")
    _, vw = svc.create_token(name="watcher", role="viewer")
    with TestClient(app) as client:
        resp = client.get("/api/v1/schedules", headers=_h(op))
        assert resp.status_code == 200
        assert resp.json() == [
            {
                "id": row["id"], "repo": "app", "cron": "0 3 * * *", "ref": "main",
                "workflow": None, "event": None, "enabled": True,
                "next_run_at": "2026-03-03T03:00:00.000000Z", "last_run_at": None,
                "last_run_id": None, "last_result": None,
                "created_at": row["created_at"], "updated_at": row["updated_at"],
            }
        ]
        assert len(client.get("/api/v1/schedules?repo=app", headers=_h(op)).json()) == 1
        assert client.get("/api/v1/schedules?repo=nope", headers=_h(op)).status_code == 404
        assert client.get("/api/v1/schedules", headers=_h(vw)).status_code == 403
        assert client.get("/api/v1/schedules").status_code == 401
        # There is no API to change schedules: admin actions are UI only.
        assert client.post(
            "/api/v1/schedules", headers=_h(op), json={"repo": "app"}
        ).status_code == 405

        def call(token: str, args: dict) -> dict:
            return client.post(
                "/mcp",
                headers=_h(token),
                json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "list_schedules", "arguments": args},
                },
            ).json()

        res = call(op, {"repo": "app"})
        assert res["result"]["structuredContent"]["result"][0]["cron"] == "0 3 * * *"
        assert call(vw, {})["error"]["data"]["http_status"] == 403

        actions = [a["action"] for a in svc.db.list_audit_logs(limit=50)]
        assert actions.count("schedules.list") >= 5


@pytest.mark.parametrize("expr", ["² 3 * * *", "0 3 * * ①", "*/³ * * * *", "٣ 3 * * *"])
def test_unicode_digits_give_a_cron_error(expr: str) -> None:
    """Review 4 C2: characters ``str.isdigit()`` accepts but ``int()`` doesn't (or that aren't
    plain digits) are a form error, not a 500."""
    with pytest.raises(CronError):
        CronExpression.parse(expr)
