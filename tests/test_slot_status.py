"""Level 1 tests for the slot status shown on the Repositories page (ACT-15).

The page reads the slots from ``GET /admin/api/repos``; how it shows them is checked in
frontend/src/pages/repos/repos.test.tsx and tests/browser/test_repos.py.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings
from tests.admin_api_client import AdminApi


class _RunningTask:
    """Stands in for the scheduler task, so the worker counts as started without running it."""

    def done(self) -> bool:
        return False


def _slots(settings: Settings, setup=None) -> list[dict[str, Any]]:
    app = create_app(settings)
    worker = app.state.worker
    worker._worker_task = _RunningTask()
    if setup is not None:
        setup(worker)
    with TestClient(app) as client:
        resp = AdminApi(client).get("/repos")
        assert resp.status_code == 200 and resp.headers["content-type"].startswith("application/json")
        return resp.json()["slots"]


def test_one_ready_slot(test_settings: Settings) -> None:
    assert _slots(test_settings) == [
        {"slot_id": "slot-0", "state": "ready", "detail": "Waiting for a run", "run_id": None}
    ]


def test_several_slots_show_their_own_state(test_settings: Settings) -> None:
    settings = dataclasses.replace(
        test_settings,
        docker_hosts=("unix:///a.sock", "unix:///b.sock", "unix:///c.sock"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
    )

    def setup(worker) -> None:
        worker.slots[1].active_run_id = "run_busy123"
        worker.slots[2].pruning = True

    slots = _slots(settings, setup)
    assert [(s["slot_id"], s["state"], s["run_id"]) for s in slots] == [
        ("slot-0", "ready", None),
        ("slot-1", "busy", "run_busy123"),
        ("slot-2", "cleaning", None),
    ]
    assert slots[2]["detail"] == "Removing old images"


def test_unavailable_slot_shows_reason(test_settings: Settings) -> None:
    settings = dataclasses.replace(
        test_settings,
        docker_hosts=("unix:///a.sock", "unix:///b.sock"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
    )

    def setup(worker) -> None:
        worker.slots[0].healthy = False
        worker.slots[0].unhealthy_reason = "Startup cleanup failed <&>"

    slots = _slots(settings, setup)
    assert [s["state"] for s in slots] == ["unavailable", "ready"]
    # The reason is sent as JSON text; React shows it as text, never as HTML.
    assert slots[0]["detail"] == "Startup cleanup failed <&>"


def test_slots_show_runner_off_when_worker_is_not_running(test_settings: Settings) -> None:
    app = create_app(test_settings)  # enable_worker=False: the scheduler never starts
    with TestClient(app) as client:
        slots = AdminApi(client).get("/repos").json()["slots"]
    assert [(s["slot_id"], s["state"]) for s in slots] == [("slot-0", "off")]
    assert "not running" in slots[0]["detail"]
