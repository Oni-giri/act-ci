"""Level 1 tests for drain mode (ACT-33): finish active runs, keep queued ones, restart safely."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import re
import signal
from pathlib import Path

from fastapi.testclient import TestClient

from act_ci.app import create_app, install_drain_signal_handlers, remove_drain_signal_handlers
from act_ci.config import Settings, load_settings
from act_ci.queue_policy import DRAIN_WAIT_REASON
from act_ci.ui_routes import ADMIN_PRINCIPAL


def _settings(tmp_path: Path) -> Settings:
    return dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        check_live_host_ram=False,
        docker_binary="nonexistent-docker-cli",
    )


def _app(tmp_path: Path):
    app = create_app(_settings(tmp_path))
    svc = app.state.service
    svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    _, op_token = svc.create_token(name="agent", role="operator")
    _, vw_token = svc.create_token(name="watcher", role="viewer")
    return app, op_token, vw_token


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m
    return m.group(1)


def test_drain_keeps_queued_runs_lets_active_finish_and_shows_safe_to_restart(
    tmp_path: Path,
) -> None:
    app, op, vw = _app(tmp_path)
    worker = app.state.worker
    db = app.state.db
    with TestClient(app) as client:
        r_active = client.post("/api/v1/runs", headers=_h(op), json={"repo": "app"}).json()
        claimed = worker._claim_next(["slot-0"])
        assert claimed is not None and claimed["id"] == r_active["id"]
        r_queued = client.post("/api/v1/runs", headers=_h(op), json={"repo": "app"}).json()

        status = client.get("/api/v1/queue", headers=_h(vw)).json()
        assert status == {
            "draining": False,
            "drain_started_at": None,
            "active_runs": 1,
            "queued_runs": 1,
            "safe_to_restart": False,
        }

        # Viewers can't drain; operators can.
        assert client.post(
            "/api/v1/queue/drain", headers=_h(vw), json={"draining": True}
        ).status_code == 403
        resp = client.post("/api/v1/queue/drain", headers=_h(op), json={"draining": True})
        assert resp.status_code == 200
        body = resp.json()
        assert body["draining"] is True and body["drain_started_at"]
        assert body["active_runs"] == 1 and body["safe_to_restart"] is False

        # The active run keeps going; nothing new starts, and the queued run says why.
        db.release_run_reservation(r_active["id"])
        assert worker._claim_next(["slot-0"]) is None
        q = client.get(f"/api/v1/runs/{r_queued['id']}", headers=_h(vw)).json()
        assert q["status"] == "queued"
        assert q["wait_reason"] == DRAIN_WAIT_REASON
        assert db.get_run(r_active["id"])["status"] == "running"

        # Once the active run finishes, it's safe to restart.
        db.finish_run(r_active["id"], status="passed", exit_code=0)
        status = client.get("/api/v1/queue", headers=_h(op)).json()
        assert status["active_runs"] == 0 and status["queued_runs"] == 1
        assert status["safe_to_restart"] is True

        # Turning drain off lets the queue continue.
        resp = client.post("/api/v1/queue/drain", headers=_h(op), json={"draining": False})
        assert resp.json()["draining"] is False and resp.json()["safe_to_restart"] is False
        claimed = worker._claim_next(["slot-0"])
        assert claimed is not None and claimed["id"] == r_queued["id"]

        actions = [a["action"] for a in db.list_audit_logs(limit=50)]
        assert "queue.drain_on" in actions and "queue.drain_off" in actions


def test_busy_slot_counts_as_active_until_cleanup_ends(tmp_path: Path) -> None:
    app, _, _ = _app(tmp_path)
    svc = app.state.service
    svc.set_drain_mode(ADMIN_PRINCIPAL, True)
    st = app.state.worker.slots[0]
    st.active_run_id = "run_cleaning"  # finished run whose cleanup still runs
    try:
        status = svc.current_queue_status()
        assert status.active_runs == 1 and status.safe_to_restart is False
    finally:
        st.active_run_id = None
    assert svc.current_queue_status().safe_to_restart is True


def test_restart_ends_drain_mode_and_queued_runs_start(tmp_path: Path) -> None:
    app, op, _ = _app(tmp_path)
    with TestClient(app) as client:
        queued = client.post("/api/v1/runs", headers=_h(op), json={"repo": "app"}).json()
        client.post("/api/v1/queue/drain", headers=_h(op), json={"draining": True})
        assert app.state.worker._claim_next(["slot-0"]) is None

    # A new process on the same data: drain mode is not kept, the queued run is still there.
    restarted = create_app(_settings(tmp_path))
    assert restarted.state.service.current_queue_status().draining is False
    assert restarted.state.db.get_run(queued["id"])["status"] == "queued"
    assert restarted.state.db.recover_interrupted_runs() == []
    claimed = restarted.state.worker._claim_next(["slot-0"])
    assert claimed is not None and claimed["id"] == queued["id"]


def test_drain_from_admin_ui_and_mcp(tmp_path: Path) -> None:
    app, op, vw = _app(tmp_path)
    svc = app.state.service
    with TestClient(app) as client:
        page = client.get("/runs")
        assert page.status_code == 200
        assert 'action="/queue/drain"' in page.text
        assert "Safe to restart" not in page.text

        # CSRF is required.
        assert client.post("/queue/drain", data={"draining": "1"}).status_code == 403
        resp = client.post(
            "/queue/drain",
            data={"csrf_token": _csrf(page.text), "draining": "1"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert svc.queue_control.draining is True
        page = client.get("/runs")
        assert "Draining" in page.text and "Safe to restart" in page.text
        assert "Stop draining" in page.text

        # Bearer tokens can't use the admin route.
        assert client.post(
            "/queue/drain", headers=_h(op), data={"draining": "0"}
        ).status_code == 403

        def call(token: str, name: str, args: dict) -> dict:
            return client.post(
                "/mcp",
                headers=_h(token),
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                },
            ).json()

        res = call(vw, "get_queue_status", {})
        assert res["result"]["structuredContent"]["draining"] is True
        assert res["result"]["structuredContent"]["safe_to_restart"] is True
        denied = call(vw, "set_drain_mode", {"draining": False})
        assert denied["error"]["data"]["http_status"] == 403
        bad = call(op, "set_drain_mode", {})
        assert bad["error"]["data"]["http_status"] == 422
        res = call(op, "set_drain_mode", {"draining": False})
        assert res["result"]["structuredContent"]["draining"] is False
        assert svc.queue_control.draining is False

        resp = client.post(
            "/queue/drain",
            data={"csrf_token": _csrf(client.get("/runs").text), "draining": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 303 and svc.queue_control.draining is False


def test_signals_turn_drain_mode_on_and_off(tmp_path: Path) -> None:
    app, _, _ = _app(tmp_path)
    svc = app.state.service

    async def scenario() -> None:
        installed = install_drain_signal_handlers(svc)
        try:
            assert set(installed) == {signal.SIGUSR1, signal.SIGUSR2}
            os.kill(os.getpid(), signal.SIGUSR1)
            await asyncio.sleep(0.05)
            assert svc.queue_control.draining is True
            os.kill(os.getpid(), signal.SIGUSR2)
            await asyncio.sleep(0.05)
            assert svc.queue_control.draining is False
        finally:
            remove_drain_signal_handlers(installed)

    asyncio.run(scenario())
