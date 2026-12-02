"""Level 1 tests for the slot status shown on the Repositories page (ACT-15)."""

from __future__ import annotations

import dataclasses
import re

from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings


class _RunningTask:
    """Stands in for the scheduler task, so the worker counts as started without running it."""

    def done(self) -> bool:
        return False


def _slot_items(html: str) -> list[tuple[str, str]]:
    """Return ``(state, text)`` for each slot shown on the page."""
    items = re.findall(r'<li class="om-card" data-slot-state="([a-z]+)"[^>]*>(.*?)</li>', html, re.S)
    return [
        (state, re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", body)).strip())
        for state, body in items
    ]


def _repos_html(settings: Settings, setup=None) -> str:
    app = create_app(settings)
    worker = app.state.worker
    worker._worker_task = _RunningTask()
    if setup is not None:
        setup(worker)
    with TestClient(app) as client:
        return client.get("/repos").text


def test_one_ready_slot(test_settings: Settings) -> None:
    html = _repos_html(test_settings)
    assert "Slot ready" not in html  # the old fixed text is gone
    assert _slot_items(html) == [("ready", "slot-0 · Ready")]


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

    html = _repos_html(settings, setup)
    items = _slot_items(html)
    assert [state for state, _ in items] == ["ready", "busy", "cleaning"]
    assert items[0][1] == "slot-0 · Ready"
    assert items[1][1] == "slot-1 · Busy · run_busy123"
    assert items[2][1] == "slot-2 · Cleaning up"
    assert 'href="/runs/run_busy123"' in html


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

    html = _repos_html(settings, setup)
    items = _slot_items(html)
    assert [state for state, _ in items] == ["unavailable", "ready"]
    assert "slot-0 · Unavailable" in items[0][1]
    # The reason is shown as text, never as HTML.
    assert "Startup cleanup failed &lt;&amp;&gt;" in html
    assert "Startup cleanup failed <&>" not in html


def test_slots_show_runner_off_when_worker_is_not_running(test_settings: Settings) -> None:
    app = create_app(test_settings)  # enable_worker=False: the scheduler never starts
    with TestClient(app) as client:
        html = client.get("/repos").text
    assert _slot_items(html) == [("off", "slot-0 · Runner off")]
