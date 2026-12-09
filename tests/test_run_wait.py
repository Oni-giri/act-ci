"""Level 1 tests for waiting for a run to finish in one call (ACT-38)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import signal
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import run_wait
from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.models import ApiError, Principal, TriggerRunRequest
from act_ci.run_wait import RunWaiters
from act_ci.ui_routes import ADMIN_PRINCIPAL


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    return dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        check_live_host_ram=False,
        docker_binary="nonexistent-docker-cli",
        **overrides,
    )


def _app(tmp_path: Path, **overrides: Any):
    app = create_app(_settings(tmp_path, **overrides))
    svc = app.state.service
    svc.create_repo_admin(
        name="app",
        git_url="https://github.com/example/app.git",
        credential_type="none",
        secrets_dict={"DEPLOY_KEY": "sekret_value_123456"},
    )
    op_meta, op = svc.create_token(name="agent", role="operator")
    vw_meta, vw = svc.create_token(name="watcher", role="viewer")
    # Tests don't want to wait 5 s for the fallback re-check unless they say so.
    svc.run_waiters.recheck_seconds = 30.0
    return app, {"op": op, "vw": vw, "op_id": op_meta["id"], "vw_id": vw_meta["id"]}


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _queue_run(app, private: bool = False) -> str:
    run = app.state.service.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main", private=private)
    )
    return run.id


def _fail_run(app, run_id: str) -> None:
    db = app.state.db
    db.upsert_step_log(
        run_id, job_id="build", job_name="Build", step_id="1", step_name="Checkout",
        status="passed", exit_code=0, append_text="ok\n",
    )
    db.upsert_step_log(
        run_id, job_id="build", job_name="Build", step_id="2",
        step_name="Test with sekret_value_123456", status="failed", exit_code=2,
        append_text="boom\n",
    )
    db.finish_run(run_id, status="failed", exit_code=2, error_message="act exited with 2")


def _principal(kind: Any, token_id: int) -> Principal:
    return Principal(role=kind, token_id=token_id, token_name=kind, source="api")


def _mcp(client: TestClient, token: str, args: dict[str, Any]) -> dict[str, Any]:
    resp = client.post(
        "/mcp",
        headers=_h(token),
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "wait_for_run", "arguments": args},
        },
    )
    assert resp.status_code == 200
    return resp.json()


# ---- already finished, API and MCP ----


def test_finished_run_returns_at_once_with_failed_steps_over_api_and_mcp(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    run_id = _queue_run(app)
    _fail_run(app, run_id)
    with TestClient(app) as client:
        started = time.monotonic()
        resp = client.get(f"/api/v1/runs/{run_id}/wait", headers=_h(t["op"]))
        assert time.monotonic() - started < 2
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed" and body["finished"] is True
        assert body["conclusion"] == "failed"
        assert body["exit_code"] == 2
        assert body["timed_out"] is False and body["wait_ended"] == "finished"
        assert body["waited_seconds"] == 0.0
        assert body["hint"] is None
        assert body["failed_jobs"] == [
            {
                "job_id": "build",
                "job_name": "Build",
                "failed_steps": [
                    {"step_id": "2", "step_name": "Test with ***", "exit_code": 2}
                ],
            }
        ]
        assert "sekret_value_123456" not in resp.text

        data = _mcp(client, t["op"], {"run_id": run_id})
        result = data["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["conclusion"] == "failed"
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_waiting_tool_is_listed_for_operators_and_viewers(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    with TestClient(app) as client:
        for token in (t["op"], t["vw"]):
            resp = client.post(
                "/mcp", headers=_h(token), json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            tools = {tool["name"]: tool for tool in resp.json()["result"]["tools"]}
            assert "wait_for_run" in tools
            schema = tools["wait_for_run"]["inputSchema"]
            assert schema["properties"]["timeout_seconds"]["default"] == 45


# ---- run state changes ----


async def test_wait_returns_when_the_run_finishes_on_another_thread(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    run_id = _queue_run(app)
    op = _principal("operator", t["op_id"])

    task = asyncio.create_task(svc.wait_for_run(op, run_id, 30))
    await asyncio.sleep(0.1)
    assert not task.done()
    assert svc.run_waiters.waiting == 1
    started = time.monotonic()
    thread = threading.Thread(target=_fail_run, args=(app, run_id))
    thread.start()
    result = await asyncio.wait_for(task, 5)
    thread.join()
    assert time.monotonic() - started < 2  # woken, not the 30 s re-check
    assert result.finished and result.conclusion == "failed"
    assert result.wait_ended == "finished" and not result.timed_out
    assert result.waited_seconds > 0
    assert svc.run_waiters.waiting == 0


async def test_cancelling_a_queued_run_wakes_its_waiters(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    run_id = _queue_run(app)
    task = asyncio.create_task(svc.wait_for_run(_principal("viewer", t["vw_id"]), run_id, 30))
    await asyncio.sleep(0.05)
    svc.cancel_run(_principal("operator", t["op_id"]), run_id)
    result = await asyncio.wait_for(task, 2)
    assert result.conclusion == "cancelled" and result.wait_ended == "finished"


async def test_slow_recheck_finds_runs_that_end_without_a_notification(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    svc.run_waiters.recheck_seconds = 0.1
    run_id = _queue_run(app)
    task = asyncio.create_task(svc.wait_for_run(_principal("operator", t["op_id"]), run_id, 30))
    await asyncio.sleep(0.05)
    # As if another process finished it.
    with app.state.db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET status = 'passed', started_at = created_at, finished_at = created_at "
            "WHERE id = ?",
            (run_id,),
        )
    result = await asyncio.wait_for(task, 2)
    assert result.conclusion == "passed"
    assert result.failed_jobs == []


async def test_reads_while_waiting_are_slow_not_a_tight_loop(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    svc.run_waiters.recheck_seconds = 0.2
    run_id = _queue_run(app)
    reads = 0
    real_get_run = app.state.db.get_run

    def counting_get_run(rid: str):
        nonlocal reads
        reads += 1
        return real_get_run(rid)

    app.state.db.get_run = counting_get_run  # type: ignore[method-assign]
    result = await svc.wait_for_run(_principal("operator", t["op_id"]), run_id, 1)
    assert result.timed_out
    assert reads <= 8  # one read every 0.2 s, plus the first ones


# ---- timeouts and the clamp ----


def test_timeout_returns_the_current_status(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    run_id = _queue_run(app)
    with TestClient(app) as client:
        started = time.monotonic()
        resp = client.get(
            f"/api/v1/runs/{run_id}/wait", params={"timeout_seconds": 0.3}, headers=_h(t["op"])
        )
        assert 0.25 < time.monotonic() - started < 3
        body = resp.json()
        assert body["status"] == "queued" and body["finished"] is False
        assert body["conclusion"] is None
        assert body["timed_out"] is True and body["wait_ended"] == "timeout"
        assert body["timeout_seconds"] == 0.3 and body["timeout_clamped"] is False
        assert body["wait_reason"]
        assert "again" in body["hint"]

        zero = _mcp(client, t["op"], {"run_id": run_id, "timeout_seconds": 0})
        result = zero["result"]["structuredContent"]
        assert result["timed_out"] is True and result["waited_seconds"] == 0.0


def test_large_timeouts_are_clamped_to_the_maximum(tmp_path: Path) -> None:
    app, t = _app(tmp_path, run_wait_max_seconds=1)
    run_id = _queue_run(app)
    with TestClient(app) as client:
        started = time.monotonic()
        data = _mcp(client, t["op"], {"run_id": run_id, "timeout_seconds": 100000})
        assert time.monotonic() - started < 5
        result = data["result"]["structuredContent"]
        assert result["timeout_seconds"] == 1 and result["timeout_clamped"] is True
        assert result["timed_out"] is True


def test_clamp_defaults_and_rejects_bad_values() -> None:
    waiters = RunWaiters()
    assert waiters.clamp(None) == (45.0, False)
    assert waiters.clamp(10) == (10.0, False)
    assert waiters.clamp(301) == (300.0, True)
    for bad in (-1, "10", True, float("nan"), float("inf")):
        with pytest.raises(ApiError) as exc:
            waiters.clamp(bad)
        assert exc.value.status_code == 422
    # A maximum below the default lowers the default too; 0 turns waiting off.
    assert RunWaiters(max_seconds=20).clamp(None) == (20.0, False)
    assert RunWaiters(max_seconds=0).clamp(None) == (0.0, False)


def test_huge_integer_timeouts_are_clamped_not_a_server_error(tmp_path: Path) -> None:
    # JSON integers have no size limit, and float() can't hold 10**400 (agy F-16).
    waiters = RunWaiters()
    assert waiters.clamp(10**400) == (300.0, True)
    with pytest.raises(ApiError) as exc:
        waiters.clamp(-(10**400))
    assert exc.value.status_code == 422
    app, t = _app(tmp_path, run_wait_max_seconds=1)
    run_id = _queue_run(app)
    with TestClient(app) as client:
        data = _mcp(client, t["op"], {"run_id": run_id, "timeout_seconds": 10**400})
        result = data["result"]["structuredContent"]
        assert result["timeout_seconds"] == 1 and result["timeout_clamped"] is True


def test_bad_arguments_are_refused(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    run_id = _queue_run(app)
    with TestClient(app) as client:
        assert client.get(
            f"/api/v1/runs/{run_id}/wait", params={"timeout_seconds": -1}, headers=_h(t["op"])
        ).status_code == 422
        for args in (
            {"run_id": run_id, "timeout_seconds": "soon"},
            {"run_id": run_id, "timeout_seconds": -5},
            {"run_id": run_id, "extra": 1},
            {},
        ):
            error = _mcp(client, t["op"], args)["error"]
            assert error["data"]["http_status"] == 422, args


# ---- waiter limits ----


async def test_waiter_limit_per_token_returns_status_at_once(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    svc.run_waiters.max_per_token = 2
    run_id = _queue_run(app)
    op = _principal("operator", t["op_id"])
    tasks = [asyncio.create_task(svc.wait_for_run(op, run_id, 30)) for _ in range(2)]
    await asyncio.sleep(0.05)
    started = time.monotonic()
    over = await svc.wait_for_run(op, run_id, 30)
    assert time.monotonic() - started < 1
    assert over.wait_ended == "too_many_waiters" and over.timed_out is False
    assert over.status == "queued" and over.hint
    # Another token still has room.
    other = asyncio.create_task(svc.wait_for_run(_principal("viewer", t["vw_id"]), run_id, 30))
    await asyncio.sleep(0.05)
    assert svc.run_waiters.waiting == 3
    _fail_run(app, run_id)
    results = await asyncio.wait_for(asyncio.gather(*tasks, other), 2)
    assert all(r.wait_ended == "finished" for r in results)
    assert svc.run_waiters.waiting == 0
    # Places are given back.
    again = await svc.wait_for_run(op, run_id, 1)
    assert again.wait_ended == "finished"


async def test_total_waiter_limit(tmp_path: Path) -> None:
    app, t = _app(tmp_path, run_wait_max_waiters=1)
    svc = app.state.service
    run_id = _queue_run(app)
    first = asyncio.create_task(svc.wait_for_run(_principal("operator", t["op_id"]), run_id, 30))
    await asyncio.sleep(0.05)
    over = await svc.wait_for_run(_principal("viewer", t["vw_id"]), run_id, 30)
    assert over.wait_ended == "too_many_waiters"
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert svc.run_waiters.waiting == 0  # a cancelled waiter gives its place back


# ---- permissions ----


def test_permissions_match_reading_a_run(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    old_meta, revoked = svc.create_token(name="old", role="operator")
    svc.revoke_token(old_meta["id"])
    public_id = _queue_run(app)
    private_id = _queue_run(app, private=True)
    _fail_run(app, private_id)
    db = app.state.db
    with TestClient(app) as client:
        path = f"/api/v1/runs/{public_id}/wait"
        q = {"timeout_seconds": 0}
        assert client.get(path, params=q).status_code == 401
        assert client.get(path, params=q, headers=_h(revoked)).status_code == 401
        assert client.get(path, params=q, headers=_h(t["vw"])).status_code == 200
        assert client.get(
            "/api/v1/runs/run_missing/wait", params=q, headers=_h(t["op"])
        ).status_code == 404
        assert _mcp(client, t["op"], {"run_id": "run_missing"})["error"]["code"] == -32004

        # Viewers see a private run's result, but not its step names or error (like its logs).
        before = db.count_audit_logs()
        resp = client.get(f"/api/v1/runs/{private_id}/wait", headers=_h(t["vw"]))
        assert db.count_audit_logs() == before + 1
        body = resp.json()
        assert body["conclusion"] == "failed"
        assert body["failed_jobs"] is None and body["error_message"] is None
        assert "Test with" not in resp.text
        op_body = client.get(f"/api/v1/runs/{private_id}/wait", headers=_h(t["op"])).json()
        assert op_body["failed_jobs"][0]["failed_steps"][0]["step_id"] == "2"
        assert op_body["error_message"] == "act exited with 2"


# ---- drain, shutdown and disconnects ----


async def test_drain_releases_waiters_for_queued_runs_only(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    running_id = _queue_run(app)
    assert app.state.worker._claim_next(["slot-0"])["id"] == running_id
    queued_id = _queue_run(app)
    op = _principal("operator", t["op_id"])
    on_queued = asyncio.create_task(svc.wait_for_run(op, queued_id, 30))
    on_running = asyncio.create_task(svc.wait_for_run(op, running_id, 30))
    await asyncio.sleep(0.05)

    svc.set_drain_mode(op, True)
    result = await asyncio.wait_for(on_queued, 2)
    assert result.wait_ended == "draining" and result.status == "queued" and result.hint
    await asyncio.sleep(0.05)
    assert not on_running.done()  # running runs still finish while draining

    # New waits on queued runs don't wait while draining.
    assert (await svc.wait_for_run(op, queued_id, 30)).wait_ended == "draining"
    app.state.db.finish_run(running_id, status="passed", exit_code=0)
    assert (await asyncio.wait_for(on_running, 2)).conclusion == "passed"


async def test_shutdown_releases_waiters_and_new_calls_do_not_wait(tmp_path: Path) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    run_id = _queue_run(app)
    op = _principal("operator", t["op_id"])
    task = asyncio.create_task(svc.wait_for_run(op, run_id, 30))
    await asyncio.sleep(0.05)
    svc.run_waiters.close()
    result = await asyncio.wait_for(task, 2)
    assert result.wait_ended == "shutting_down" and result.status == "queued"
    assert (await svc.wait_for_run(op, run_id, 30)).wait_ended == "shutting_down"
    svc.run_waiters.open()
    assert (await svc.wait_for_run(op, run_id, 0.05)).wait_ended == "timeout"


async def test_shutdown_signal_releases_waiters_then_calls_the_old_handler() -> None:
    waiters = RunWaiters()
    calls: list[int] = []
    original = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda signum, frame: calls.append(signum))
    try:
        previous = run_wait.install_release_signal_handlers(waiters)
        assert signal.SIGTERM in previous
        event_task = asyncio.create_task(
            waiters.wait(
                {"id": "run_x", "status": "running"},
                key="k",
                seconds=30,
                read_run=lambda rid: {"id": rid, "status": "running"},
                draining=lambda: False,
            )
        )
        await asyncio.sleep(0.05)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        _, ended, _ = await asyncio.wait_for(event_task, 2)
        assert ended == "shutting_down"
        assert calls == [signal.SIGTERM]
        run_wait.remove_release_signal_handlers(previous)
        assert signal.getsignal(signal.SIGTERM) is not handler
    finally:
        signal.signal(signal.SIGTERM, original)
        signal.signal(signal.SIGINT, signal.default_int_handler)


@pytest.mark.parametrize("surface", ["api", "mcp"])
async def test_client_disconnect_releases_the_waiter(tmp_path: Path, surface: str) -> None:
    app, t = _app(tmp_path)
    svc = app.state.service
    run_id = _queue_run(app)
    gone = asyncio.Event()
    if surface == "api":
        method, path = "GET", f"/api/v1/runs/{run_id}/wait"
        query, request_body = b"timeout_seconds=60", b""
    else:
        method, path, query = "POST", "/mcp", b""
        request_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "wait_for_run",
                    "arguments": {"run_id": run_id, "timeout_seconds": 60},
                },
            }
        ).encode()
    messages = [{"type": "http.request", "body": request_body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop(0)
        await gone.wait()
        return {"type": "http.disconnect"}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": [
            (b"authorization", f"Bearer {t['op']}".encode()),
            (b"host", b"test"),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 5000),
        "server": ("test", 80),
        "root_path": "",
    }
    request = asyncio.create_task(app(scope, receive, send))
    await asyncio.sleep(0.1)
    assert svc.run_waiters.waiting == 1
    started = time.monotonic()
    gone.set()
    await asyncio.wait_for(request, 2)
    assert time.monotonic() - started < 1
    assert svc.run_waiters.waiting == 0
    chunks = [m.get("body", b"") for m in sent if m["type"] == "http.response.body"]
    body = json.loads(b"".join(chunks))
    if surface == "mcp":
        body = body["result"]["structuredContent"]
    assert body["wait_ended"] == "disconnected"


def test_settings_have_safe_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACT_CI_RUN_WAIT_MAX_SECONDS", raising=False)
    monkeypatch.delenv("ACT_CI_RUN_WAIT_MAX_WAITERS", raising=False)
    cfg = load_settings()
    assert cfg.run_wait_max_seconds == 300 and cfg.run_wait_max_waiters == 100
    monkeypatch.setenv("ACT_CI_RUN_WAIT_MAX_SECONDS", "120")
    monkeypatch.setenv("ACT_CI_RUN_WAIT_MAX_WAITERS", "-3")
    cfg = load_settings()
    assert cfg.run_wait_max_seconds == 120 and cfg.run_wait_max_waiters == 0


def test_a_batch_waits_at_most_once(tmp_path: Path) -> None:
    """Review 4 C3: a batch runs its items one after another, so N waits held one request for
    N times the maximum. Only the first wait_for_run of a batch waits; the others are refused,
    and a wait sent as a notification doesn't wait at all."""
    import time

    app, tok = _app(tmp_path, run_wait_max_seconds=1)
    run_id = _queue_run(app)

    def wait_call(i: int | None) -> dict[str, Any]:
        call: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "wait_for_run", "arguments": {"run_id": run_id, "timeout_seconds": 1}},
        }
        if i is not None:
            call["id"] = i
        return call

    with TestClient(app) as client:
        started = time.monotonic()
        resp = client.post("/mcp", headers=_h(tok["vw"]), json=[wait_call(i) for i in range(4)])
        took = time.monotonic() - started
        assert resp.status_code == 200
        replies = resp.json()
        assert took < 1.9, f"one request waited {took:.1f}s with a 1s maximum wait"
        assert [r["id"] for r in replies] == [0, 1, 2, 3]
        assert replies[0]["result"]["structuredContent"]["timed_out"] is True
        assert all("one wait_for_run call per batch" in r["error"]["message"] for r in replies[1:])

        started = time.monotonic()
        resp = client.post("/mcp", headers=_h(tok["vw"]), json=wait_call(None))
        assert resp.status_code == 202
        assert time.monotonic() - started < 0.9

        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        resp = client.post("/mcp", headers=_h(tok["vw"]), json=[ping] * 101)
        assert resp.status_code == 400
        assert "at most 100" in resp.json()["error"]["message"]


def test_failed_jobs_skip_acts_own_output_and_count_timed_out_jobs(tmp_path: Path) -> None:
    """act's ``__act__`` output isn't a job; in a timed-out run, jobs cut off (steps ended
    ``cancelled``) are failures, as "Rerun failed jobs" treats them."""
    app, tok = _app(tmp_path)
    db = app.state.db
    failed = _queue_run(app)
    db.upsert_step_log(
        failed, job_id="build", job_name="Build", step_id="1", step_name="Test",
        status="failed", exit_code=1, append_text="boom\n",
    )
    db.upsert_step_log(
        failed, job_id="__act__", job_name="act", step_id="output", step_name="Main",
        status="failed", exit_code=1, append_text="Error: Job 'build' failed\n",
    )
    db.finish_run(failed, status="failed", exit_code=1)

    timed_out = _queue_run(app)
    db.upsert_step_log(
        timed_out, job_id="e2e", job_name="E2E", step_id="1", step_name="Browser tests",
        status="cancelled", append_text="still going\n",
    )
    db.finish_run(timed_out, status="timed_out", error_message="Run timed out")

    with TestClient(app) as client:
        for run_id, want in ((failed, ["build"]), (timed_out, ["e2e"])):
            r = client.get(
                f"/api/v1/runs/{run_id}/wait", params={"timeout_seconds": 0}, headers=_h(tok["op"])
            )
            assert r.status_code == 200, r.text
            assert [j["job_id"] for j in r.json()["failed_jobs"]] == want
