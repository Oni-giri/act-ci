"""Level 1 tests for ACT-36: jobs reach act's artifact server through the slot's proxy.

The real path (a job on the jobs network, the proxy container, act's artifact server) needs
Docker. These tests check each piece with fakes: the proxy and relay pass bytes to a fake
artifact server, and a stub act shows what Act-CI gives it.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from act_ci import cache_proxy
from act_ci import runner as runner_module
from act_ci.artifact_relay import ArtifactRelay, artifact_server_port
from act_ci.cache_proxy import ARTIFACTS, CACHE, CacheProxy, proxy_from_env
from act_ci.config import Settings
from act_ci.job_network import JobNetworkError
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.test_dep_cache import MAIN, _cache_worker, _fake_clone, _run

LOCAL = "127.0.0.1"


# ---- The proxy and the relay ----


def test_artifact_proxy_files_are_separate_from_the_cache_proxys(tmp_path: Path) -> None:
    assert cache_proxy.socket_path(tmp_path, 1) == tmp_path / "slot-1.sock"
    assert cache_proxy.socket_path(tmp_path, 1, ARTIFACTS) == tmp_path / "slot-1-artifacts.sock"
    cache_proxy.write_address(tmp_path, 0, "10.20.0.3:8756")
    cache_proxy.write_address(tmp_path, 0, "10.20.0.3:8757", ARTIFACTS)
    assert cache_proxy.read_address(tmp_path, 0, CACHE) == "10.20.0.3:8756"
    assert cache_proxy.read_address(tmp_path, 0, ARTIFACTS) == "10.20.0.3:8757"
    assert cache_proxy.read_address(tmp_path, 1, ARTIFACTS) is None
    with pytest.raises(ValueError):
        cache_proxy.socket_path(tmp_path, 0, "../x")
    with pytest.raises(ValueError):
        CacheProxy(tmp_path, 0, 1, "other")


def test_artifact_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    names = (
        "ACT_CI_ARTIFACT_PROXY_SLOT",
        "ACT_CI_ARTIFACT_PROXY_PORT",
        "ACT_CI_ARTIFACT_PROXY_ADDRESS",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ACT_CI_CACHE_DIR", "/var/run/actci-cache")
    proxy, configured = proxy_from_env(ARTIFACTS, *names)
    assert (proxy.kind, proxy.slot_index, proxy.port, configured) == (ARTIFACTS, 0, 8757, None)
    assert proxy.folder == Path("/var/run/actci-cache")
    monkeypatch.setenv("ACT_CI_ARTIFACT_PROXY_SLOT", "1")
    monkeypatch.setenv("ACT_CI_ARTIFACT_PROXY_ADDRESS", "10.21.0.4")
    proxy, configured = proxy_from_env(ARTIFACTS, *names)
    assert (proxy.slot_index, configured) == (1, "10.21.0.4")
    monkeypatch.setenv("ACT_CI_ARTIFACT_PROXY_ADDRESS", "127.0.0.1")
    with pytest.raises(SystemExit, match="ACT_CI_ARTIFACT_PROXY_ADDRESS"):
        proxy_from_env(ARTIFACTS, *names)


async def test_jobs_reach_acts_artifact_server_through_the_proxy_and_relay(tmp_path: Path) -> None:
    """job -> proxy (TCP) -> shared socket -> relay in web -> act's server on loopback."""
    seen: list[bytes] = []

    async def fake_act_server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        body = await reader.readexactly(int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0]))
        seen.append(head + body)
        host = head.split(b"Host: ")[1].split(b"\r\n")[0]
        reply = b'{"fileContainerResourceUrl":"http://' + host + b'/upload/1"}'
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(reply), reply))
        await writer.drain()
        writer.close()

    act = await asyncio.start_server(fake_act_server, LOCAL, 0)
    act_port = act.sockets[0].getsockname()[1]
    folder = tmp_path / "p"
    relay = ArtifactRelay(cache_proxy.socket_path(folder, 0, ARTIFACTS), act_port)
    await relay.start()
    proxy = CacheProxy(folder, 0, 0, ARTIFACTS)
    tcp = await asyncio.start_server(proxy.handle, LOCAL, 0)
    proxy_port = tcp.sockets[0].getsockname()[1]
    try:
        mode = stat.S_IMODE(os.stat(relay.socket_path).st_mode)
        assert mode == 0o660

        async def ask(payload: bytes) -> bytes:
            reader, writer = await asyncio.open_connection(LOCAL, proxy_port)
            writer.write(payload)
            await writer.drain()
            data = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            return data

        body = os.urandom(200_000)
        request = (
            b"PUT /upload/1?itemPath=a/b.txt HTTP/1.1\r\nHost: 10.20.0.3:8757\r\n"
            b"Authorization: Bearer tok\r\nContent-Length: %d\r\n\r\n" % len(body)
        ) + body
        answer = await ask(request)
        assert answer.startswith(b"HTTP/1.1 200 OK")
        # act builds its URLs from the Host header, which reaches it unchanged.
        assert b"http://10.20.0.3:8757/upload/1" in answer
        assert seen == [request]

        # Without act's server (between runs), connections are just closed.
        act.close()
        await act.wait_closed()
        assert await ask(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n") == b""
    finally:
        tcp.close()
        await tcp.wait_closed()
        act.close()
        await relay.close()
    assert not relay.socket_path.exists()


def test_each_slot_has_its_own_artifact_server_port() -> None:
    assert [artifact_server_port(i) for i in range(3)] == [34567, 34568, 34569]


# ---- What runs get ----


def _artifact_worker(
    test_settings: Settings, tmp_path: Path, *, address: str | None = "10.20.0.3:8757", **kw: Any
) -> tuple[Any, Any]:
    folder = tmp_path / "proxy"
    values = {"cache_max_mb": 0, "artifacts_max_mb": 50, **kw}
    worker, svc = _cache_worker(test_settings, address=None, cache_dir=folder, **values)
    folder.mkdir()
    if address:
        cache_proxy.write_address(folder, 0, address, ARTIFACTS)
    return worker, svc


def _record_firewall(monkeypatch: pytest.MonkeyPatch, fail_with: str | None = None) -> list[Any]:
    calls: list[Any] = []

    async def fake_apply(docker_host: str, networks: list[str], **kwargs: Any) -> bool:
        endpoints = list(kwargs.get("tcp_endpoints", []))
        calls.append(endpoints)
        if fail_with and fail_with in endpoints:
            raise JobNetworkError("The Docker sidecar couldn't apply the job network rules")
        return True

    monkeypatch.setattr(runner_module, "apply_allowed_networks", fake_apply)
    return calls


def _record_act(worker: Any, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []

    async def fake_act(**kwargs: Any) -> int:
        seen.append(kwargs["slot_state"].artifact_url)
        return 0

    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    return seen


async def test_runs_that_keep_artifacts_open_the_firewall_for_the_artifact_proxy_only(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _artifact_worker(test_settings, tmp_path)
    calls = _record_firewall(monkeypatch)
    seen = _record_act(worker, monkeypatch)
    try:
        assert (await _run(worker, svc)).status == "passed"
        assert calls == [[], ["10.20.0.3:8757"]]
        assert seen == ["http://10.20.0.3:8757"]
        slot_state = worker.slots[0]
        assert slot_state.artifact_url is None  # nothing is left for the next run
        relay = worker._artifact_relays["slot-0"]
        assert relay.socket_path == tmp_path / "proxy" / "slot-0-artifacts.sock"
        assert relay.socket_path.exists() and relay.target_port == 34567
    finally:
        await worker.stop()
    assert not (tmp_path / "proxy" / "slot-0-artifacts.sock").exists()


async def test_one_firewall_change_lets_jobs_reach_both_proxies(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _artifact_worker(test_settings, tmp_path, cache_max_mb=10)
    cache_proxy.write_address(tmp_path / "proxy", 0, "10.20.0.3:8756")
    calls = _record_firewall(monkeypatch)
    _record_act(worker, monkeypatch)
    try:
        assert (await _run(worker, svc)).status == "passed"
    finally:
        await worker.stop()
    assert calls == [[], ["10.20.0.3:8756", "10.20.0.3:8757"]]


async def test_no_artifact_exception_when_keeping_is_off(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _artifact_worker(test_settings, tmp_path, artifacts_max_mb=0)
    calls = _record_firewall(monkeypatch)
    seen = _record_act(worker, monkeypatch)
    try:
        assert (await _run(worker, svc)).status == "passed"
    finally:
        await worker.stop()
    assert calls == [[]] and seen == [None]
    assert worker._artifact_relays == {}


async def test_without_the_proxy_the_run_says_why_jobs_cant_upload(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _artifact_worker(test_settings, tmp_path, address=None)
    calls = _record_firewall(monkeypatch)
    seen = _record_act(worker, monkeypatch)
    try:
        final = await _run(worker, svc)
    finally:
        await worker.stop()
    assert final.status == "passed"
    assert calls == [[]] and seen == [None]
    log = svc.get_run_logs(ADMIN_PRINCIPAL, final.id).raw_log
    assert "artifact proxy isn't running" in log and "COMPOSE_PROFILES=artifacts" in log


async def test_uploads_are_dropped_if_the_sidecar_cant_add_the_exception(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _artifact_worker(test_settings, tmp_path)
    calls = _record_firewall(monkeypatch, fail_with="10.20.0.3:8757")
    seen = _record_act(worker, monkeypatch)
    try:
        assert (await _run(worker, svc)).status == "passed"
    finally:
        await worker.stop()
    assert calls == [[], ["10.20.0.3:8757"], []]  # back to the run's own rules
    assert seen == [None]


async def test_fork_pull_request_code_gets_no_artifact_proxy(
    test_settings: Settings, tmp_path: Path
) -> None:
    worker, _ = _artifact_worker(test_settings, tmp_path)
    try:
        url = await worker._artifact_proxy_url("run_x", worker.slots[0], untrusted=True)
    finally:
        await worker.stop()
    assert url is None and worker._artifact_relays == {}


async def test_act_listens_on_loopback_and_tells_jobs_the_proxys_address(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "act-call.json"
    stub = tmp_path / "stub_act.py"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "if '-C' in sys.argv:\n"
        f"    open({str(record)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], "
        "'url': os.environ.get('ACTIONS_RUNTIME_URL')}))\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    worker, svc = _artifact_worker(test_settings, tmp_path, act_binary=str(stub))
    _record_firewall(monkeypatch)
    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    try:
        assert (await _run(worker, svc)).status == "passed"
    finally:
        await worker.stop()
    call = json.loads(record.read_text())
    argv = call["argv"]
    assert argv[argv.index("--artifact-server-addr") + 1] == "127.0.0.1"
    assert argv[argv.index("--artifact-server-port") + 1] == "34567"
    assert call["url"] == "http://10.20.0.3:8757/"


# ---- Review 4: upload limits (A4) and fork runs (A7) ----


async def test_relay_cuts_uploads_past_the_runs_allowance(tmp_path: Path) -> None:
    """act's server has no size limit and writes into the data folder: the relay counts what
    jobs send and closes everything past the allowance, until the next run."""
    received = bytearray()

    async def fake_act_server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            received.extend(data)
        writer.close()

    act = await asyncio.start_server(fake_act_server, LOCAL, 0)
    act_port = act.sockets[0].getsockname()[1]
    relay = ArtifactRelay(tmp_path / "relay.sock", act_port)
    await relay.start()
    exceeded: list[int] = []
    relay.limit_uploads(100_000, on_exceeded=lambda: exceeded.append(relay.sent_bytes))

    async def send(payload: bytes) -> bytes:
        reader, writer = await asyncio.open_unix_connection(str(relay.socket_path))
        try:
            writer.write(payload)
            await writer.drain()
            writer.write_eof()
        except (ConnectionError, OSError):
            pass
        try:
            data = await asyncio.wait_for(reader.read(), 5)
        except (ConnectionError, OSError):
            data = b""
        writer.close()
        return data

    try:
        await send(b"x" * 60_000)
        await asyncio.sleep(0.05)
        assert len(received) == 60_000 and not exceeded
        await send(os.urandom(3_000_000))
        await asyncio.sleep(0.05)
        assert len(exceeded) == 1 and relay.blocked
        assert len(received) <= 100_000
        # Further connections are closed at once, so nothing more reaches act.
        await send(b"y" * 10)
        await asyncio.sleep(0.05)
        assert len(received) <= 100_000 and len(exceeded) == 1

        relay.limit_uploads(None)  # the next run
        before = len(received)
        await send(b"z" * 10)
        await asyncio.sleep(0.05)
        assert len(received) == before + 10
    finally:
        act.close()
        await relay.close()


async def test_relay_refuses_everything_between_runs(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _artifact_worker(test_settings, tmp_path)
    _record_firewall(monkeypatch)
    _record_act(worker, monkeypatch)
    try:
        assert (await _run(worker, svc)).status == "passed"
        relay = worker._artifact_relays[worker.slots[0].slot.slot_id]
        assert relay.blocked
    finally:
        await worker.stop()


async def test_act_is_stopped_when_direct_uploads_pass_the_limit(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the relay (jobs reach act directly), the watcher measures act's folder and stops
    act once jobs uploaded more than the run may keep."""
    import time

    stub = tmp_path / "stub_act.py"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, time\n"
        "if '--artifact-server-path' in sys.argv:\n"
        "    root = sys.argv[sys.argv.index('--artifact-server-path') + 1]\n"
        "    os.makedirs(os.path.join(root, '1', 'big'), exist_ok=True)\n"
        "    with open(os.path.join(root, '1', 'big', 'big.zip'), 'wb') as f:\n"
        "        f.write(os.urandom(3 * 1024 * 1024))\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setattr(runner_module, "ARTIFACT_WATCH_SECONDS", 0.05)
    worker, svc = _artifact_worker(
        test_settings, tmp_path, address=None, act_binary=str(stub), artifacts_run_max_mb=1
    )
    _record_firewall(monkeypatch)
    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    started = time.monotonic()
    try:
        final = await _run(worker, svc)
    finally:
        await worker.stop()
    assert time.monotonic() - started < 20
    assert final.status == "failed"
    assert "ACT_CI_ARTIFACTS_RUN_MAX_MB" in (final.error_message or "")
    log = svc.get_run_logs(ADMIN_PRINCIPAL, final.id).raw_log
    assert "Artifact upload limit" in log or "act is stopped" in log
    files = svc.list_run_artifacts(ADMIN_PRINCIPAL, final.id).files
    assert all(f.size_bytes <= 1024 * 1024 for f in files)


def test_fork_runs_get_no_artifact_server_unless_asked_for(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A7: fork runs keep nothing, so act doesn't start an artifact server for them."""
    import dataclasses

    from act_ci.artifacts import artifact_server_enabled

    keeping = dataclasses.replace(test_settings, artifacts_max_mb=50)
    monkeypatch.delenv("ACT_CI_ARTIFACT_SERVER", raising=False)
    assert artifact_server_enabled(keeping)
    assert not artifact_server_enabled(keeping, untrusted=True)
    monkeypatch.setenv("ACT_CI_ARTIFACT_SERVER", "1")
    assert artifact_server_enabled(keeping, untrusted=True)
