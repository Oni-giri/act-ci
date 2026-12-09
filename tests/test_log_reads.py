"""Log reads stay off the event loop, and their responses match what they replaced."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from markupsafe import escape

from act_ci import cli, log_reads, ui_routes
from act_ci.log_reads import MAX_CONCURRENT_LOG_READS, encode_json, iter_json
from act_ci.ui_routes import ADMIN_PRINCIPAL

TRICKY_LOG = (
    "".join(chr(i) for i in range(0x20)) + "\x7f \"quoted\" back\\slash </pre> & '   é ✓ 😀\n"
)


def _add_run(app: FastAPI, *, log: str, private: bool = False, **repo: Any) -> str:
    svc = app.state.service
    if svc.db.get_repo_by_name("app") is None:
        svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git", **repo)
    row = svc.db.get_repo_by_name("app")
    run_id = svc.db.create_run(
        repo_id=row["id"], repo_name="app", requested_ref="main", workflow_path=None,
        event_name=None, is_private=private, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]
    svc.db.upsert_step_log(
        run_id, job_id="build", job_name="Build", step_id="s1", step_name="Test",
        status="passed", append_text=log,
    )
    return run_id


def _bearer(app: FastAPI, role: str = "operator") -> dict[str, str]:
    _, token = app.state.service.create_token(name=f"{role}-token", role=role)
    return {"Authorization": f"Bearer {token}"}


def _tool_call(name: str, req_id: int = 1, **arguments: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _log_requests(run_id: str, bearer: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Every way to read a run's logs, as arguments for a client's ``request()``."""
    call = _tool_call("get_run_log", run_id=run_id)
    return {
        "page": {"method": "GET", "url": f"/runs/{run_id}"},
        "live": {"method": "GET", "url": f"/runs/{run_id}/live"},
        "api": {"method": "GET", "url": f"/api/v1/runs/{run_id}/logs", "headers": bearer},
        "mcp": {"method": "POST", "url": "/mcp", "headers": bearer, "json": call},
        "mcp batch": {"method": "POST", "url": "/mcp", "headers": bearer, "json": [call]},
    }


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@pytest.mark.parametrize("piece_chars", [1, 3, 64 * 1024])
def test_json_matches_the_standard_library(
    monkeypatch: pytest.MonkeyPatch, piece_chars: int
) -> None:
    monkeypatch.setattr(log_reads, "TEXT_PIECE_CHARS", piece_chars)
    values: list[Any] = [
        {"log": TRICKY_LOG * 3, "empty": "", "é\n": [1, -2.5, 1e30, True, False, None]},
        {"nested": {"a": {}, "b": [], "c": [[], {}, [{"d": ("x", 1)}]]}},
        [], {}, "", TRICKY_LOG, 0, None,
    ]
    for value in values:
        assert encode_json(value) == JSONResponse(value).body
        for ascii_only in (True, False):
            pieces = iter_json(value, indent=2, ensure_ascii=ascii_only)
            assert "".join(pieces) == json.dumps(value, indent=2, ensure_ascii=ascii_only)
    with pytest.raises(ValueError):
        encode_json({"x": float("nan")})
    with pytest.raises(TypeError):
        encode_json({1: "x"})


@pytest.mark.parametrize("piece_chars", [1, 7, 64 * 1024])
def test_log_responses_keep_their_exact_format(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, piece_chars: int
) -> None:
    monkeypatch.setattr(log_reads, "TEXT_PIECE_CHARS", piece_chars)
    svc = client.app.state.service
    run_id = _add_run(client.app, log=TRICKY_LOG * 5)
    logs = svc.get_run_logs(ADMIN_PRINCIPAL, run_id)
    requests = _log_requests(run_id, _bearer(client.app))

    api = client.request(**requests["api"])
    assert api.headers["content-type"] == "application/json"
    assert api.content == logs.model_dump_json().encode()

    live = client.request(**requests["live"])
    run = svc.get_run_status(ADMIN_PRINCIPAL, run_id)
    live_data = {"run": run.model_dump(), "jobs": [j.model_dump() for j in logs.jobs]}
    assert live.headers["content-type"] == "application/json"
    assert live.content == JSONResponse(live_data).body

    payload = logs.model_dump()
    reply = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
            "structuredContent": payload,
            "isError": False,
        },
    }
    mcp = client.request(**requests["mcp"])
    assert mcp.headers["content-type"] == "application/json"
    assert mcp.content == JSONResponse(reply).body
    assert client.request(**requests["mcp batch"]).content == JSONResponse([reply]).body

    page = client.request(**requests["page"])
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    # Not resp.text or splitlines(): the log contains characters they could treat as newlines.
    html = page.content.decode("utf-8")
    shown = re.findall(r'<pre[^>]*class="om-log-pre">(.*?)</pre>', html, re.DOTALL)
    # The page's script also contains a matching <pre>, after these two. A step's <pre> starts
    # with a newline the HTML parser drops, and has CR as "&#13;", which the parser keeps (a
    # literal CR becomes LF), so the browser gets exactly the log (ACT-43).
    assert shown[:2] == [
        "\n" + str(escape(logs.jobs[0].steps[0].log)).replace("\r", "&#13;"),
        str(escape(logs.raw_log)),
    ]


def test_missing_and_empty_logs(client: TestClient) -> None:
    bearer = _bearer(client.app)
    run_id = _add_run(client.app, log="")
    page = client.get(f"/runs/{run_id}").text
    assert page.count("(no output)</pre>") == 2

    missing = _log_requests("run_missing", bearer)
    for name in ("page", "live", "api"):
        resp = client.request(**missing[name])
        assert resp.status_code == 404
        assert resp.json() == {"detail": "Run 'run_missing' not found"}
    assert client.request(**missing["mcp"]).json()["error"]["code"] == -32004


def test_secrets_stay_masked_wherever_the_text_is_split(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = client.app
    single, later = "supersecretvalue", "added-after-the-run"
    multi = "first-secret-line\nsecond-secret-line"
    # Stored unmasked, so only masking on read can hide these.
    log = f"a={single} b={later}\n{multi}\nend\n"
    run_id = _add_run(app, log=log, secrets_dict={"ONE": single, "MANY": multi})
    repo = app.state.service.db.get_repo_by_name("app")
    app.state.service.update_repo_admin(
        repo["id"], name="app", git_url=repo["git_url"], credential_type="none",
        secrets_updates={"LATER": later},
    )
    requests = _log_requests(run_id, _bearer(app))
    for piece_chars in (1, 2, 5, 11, 64 * 1024):
        monkeypatch.setattr(log_reads, "TEXT_PIECE_CHARS", piece_chars)
        for name, request in requests.items():
            body = client.request(**request).text
            assert "a=*** b=***" in body, name
            for secret in (single, later, *multi.splitlines()):
                assert secret not in body, (name, piece_chars)


def test_log_reads_and_their_responses_stay_off_the_event_loop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _add_run(client.app, log="output\n")
    requests = _log_requests(run_id, _bearer(client.app))
    db = client.app.state.service.db
    calls: list[tuple[str, bool]] = []

    def record(target: Any, name: str) -> None:
        real = getattr(target, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            calls.append((name, _on_event_loop()))
            return real(*args, **kwargs)

        monkeypatch.setattr(target, name, wrapper)

    record(db, "list_run_steps")
    record(log_reads, "encode_pieces")  # JSON
    record(ui_routes, "encode_pieces")  # HTML
    for name, request in requests.items():
        calls.clear()
        assert client.request(**request).status_code == 200
        assert calls == [("list_run_steps", False), ("encode_pieces", False)], name


def test_mcp_batch_keeps_its_order_and_scheduler_calls_on_the_event_loop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = client.app.state.service
    bearer = _bearer(client.app)
    run_id = _add_run(client.app, log="output\n")
    events: list[tuple[str, bool]] = []
    for name in ("trigger_run", "get_run_logs", "cancel_run"):
        real = getattr(svc, name)

        def wrapper(*args: Any, _name: str = name, _real: Any = real) -> Any:
            events.append((_name, _on_event_loop()))
            return _real(*args)

        monkeypatch.setattr(svc, name, wrapper)

    batch = [
        _tool_call("trigger_run", 1, repo="app"),
        _tool_call("get_run_log", 2, run_id=run_id),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _tool_call("cancel_run", 3, run_id=run_id),
        _tool_call("get_run_log", 4, run_id="run_missing"),
    ]
    replies = client.post("/mcp", json=batch, headers=bearer).json()
    assert [r["id"] for r in replies] == [1, 2, 3, 4]
    assert [("result" in r) for r in replies] == [True, True, True, False]
    assert events == [
        ("trigger_run", True), ("get_run_logs", False),
        ("cancel_run", True), ("get_run_logs", False),
    ]
    audited = [(a["action"], a["result"]) for a in reversed(svc.db.list_audit_logs(limit=5))]
    assert [action for action, _ in audited] == [
        "runs.trigger", "runs.logs", "mcp.notifications/initialized", "runs.cancel", "runs.logs",
    ]
    assert audited[1][1] == "ok" and audited[4][1] == "not_found"


def test_private_run_logs_stay_blocked_and_audited_for_viewers(client: TestClient) -> None:
    run_id = _add_run(client.app, log="private output\n", private=True)
    requests = _log_requests(run_id, _bearer(client.app, "viewer"))
    api = client.request(**requests["api"])
    mcp = client.request(**requests["mcp"])
    assert api.status_code == 403
    assert mcp.json()["error"]["code"] == -32003
    assert "private output" not in api.text + mcp.text
    audit = client.app.state.service.db.list_audit_logs(limit=2)
    assert [(a["source"], a["action"], a["result"]) for a in audit] == [
        ("mcp", "runs.logs", "denied:private_run"),
        ("api", "runs.logs", "denied:private_run"),
    ]


class _SlowReads:
    """Holds log reads in their threads until released."""

    def __init__(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = threading.Event()
        self.started = 0
        self.timed_out = False
        self._lock = threading.Lock()
        real = app.state.service.db.list_run_steps

        def slow(run_id: str) -> Any:
            with self._lock:
                self.started += 1
            if not self.release.wait(timeout=5):
                self.timed_out = True
            return real(run_id)

        monkeypatch.setattr(app.state.service.db, "list_run_steps", slow)

    async def wait_for(self, count: int) -> None:
        async with asyncio.timeout(4):
            while self.started < count:
                await asyncio.sleep(0.005)


@pytest.mark.parametrize("name", ["page", "live", "api", "mcp", "mcp batch"])
async def test_server_answers_other_requests_during_a_slow_log_read(
    app_instance: FastAPI, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    run_id = _add_run(app_instance, log="output\n")
    request = _log_requests(run_id, _bearer(app_instance))[name]
    reads = _SlowReads(app_instance, monkeypatch)
    transport = httpx.ASGITransport(app=app_instance)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        slow = asyncio.create_task(http.request(**request))
        try:
            await reads.wait_for(1)
            assert (await http.get("/healthz")).status_code == 200
            assert not slow.done()
        finally:
            reads.release.set()
        assert (await slow).status_code == 200
    assert not reads.timed_out


async def test_only_a_few_log_reads_run_at_once_and_failed_logins_never_wait(
    app_instance: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _add_run(app_instance, log="output\n")
    bearer = _bearer(app_instance)
    reads = _SlowReads(app_instance, monkeypatch)
    requests = _log_requests(run_id, bearer)
    transport = httpx.ASGITransport(app=app_instance)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        tasks = [asyncio.create_task(http.request(**r)) for r in requests.values()]
        try:
            await reads.wait_for(MAX_CONCURRENT_LOG_READS)
            await asyncio.sleep(0.1)
            assert reads.started == MAX_CONCURRENT_LOG_READS < len(tasks)

            bad = {"Authorization": "Bearer wrong"}
            async with asyncio.timeout(2):
                assert (await http.get("/healthz")).status_code == 200
                assert (await http.get("/runs")).status_code == 200  # uses a worker thread too
                for bad_request in (requests["api"], requests["mcp"]):
                    resp = await http.request(**{**bad_request, "headers": bad})
                    assert resp.status_code == 401
        finally:
            reads.release.set()
        assert [r.status_code for r in await asyncio.gather(*tasks)] == [200] * len(tasks)
    assert reads.started == len(tasks)
    assert not reads.timed_out


async def test_failed_log_reads_free_their_place(app_instance: FastAPI) -> None:
    bearer = _bearer(app_instance)
    requests = _log_requests("run_missing", bearer)
    transport = httpx.ASGITransport(app=app_instance)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        async with asyncio.timeout(4):
            for _ in range(MAX_CONCURRENT_LOG_READS + 1):
                assert (await http.request(**requests["api"])).status_code == 404


def test_server_start_shortens_the_thread_switch_interval(
    monkeypatch: pytest.MonkeyPatch, test_settings: Any
) -> None:
    during_run: list[float] = []
    monkeypatch.setattr(cli, "load_settings", lambda: test_settings)
    monkeypatch.setattr(
        cli.uvicorn, "run", lambda *a, **k: during_run.append(sys.getswitchinterval())
    )
    before = sys.getswitchinterval()
    try:
        cli.main()
    finally:
        sys.setswitchinterval(before)
    assert during_run == [pytest.approx(log_reads.THREAD_SWITCH_SECONDS)]
