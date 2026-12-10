#!/usr/bin/env python3
"""Measure how long reading large run logs pauses the server's event loop.

Starts Act-CI on a free loopback port with temporary data, then requests logs through the run
page, live updates, REST API and MCP. Clients run in a separate process, so they don't compete
with the server for Python's interpreter lock. To imitate a small server:

    PYTHONPATH=src taskset -c 0,1 python scripts/bench_log_reads.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

CLIENT = """
import http.client, json, sys, time
port, count = int(sys.argv[1]), int(sys.argv[2])
method, path, body, headers = json.loads(sys.stdin.read())
times, size = [], 0
for _ in range(count):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    start = time.perf_counter()
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    size = len(resp.read())
    times.append((time.perf_counter() - start) * 1000)
    assert resp.status == 200, (resp.status, path)
    conn.close()
    time.sleep(0.05)
print(json.dumps({"ms": times, "bytes": size}))
"""

STEP_CHARS = 2 * 1024 * 1024
PROBE_SECONDS = 0.002


class LoopProbe:
    """Records how late a short timer fires, which is how long the event loop was busy."""

    def __init__(self) -> None:
        self.lags_ms: list[float] = []

    async def run(self) -> None:
        while True:
            start = time.perf_counter()
            await asyncio.sleep(PROBE_SECONDS)
            self.lags_ms.append((time.perf_counter() - start - PROBE_SECONDS) * 1000)


def _fill(size: int) -> str:
    line = "2026-12-01T00:00:00Z step output: \"quoted\" path\\to\\file ✓ lorem ipsum dolor sit amet\n"
    return (line * (size // len(line) + 1))[:size]


def _seed_run(svc, repo, steps: int, *, growing: bool) -> str:
    run_id = svc.db.create_run(
        repo_id=repo["id"], repo_name=repo["name"], requested_ref="main", workflow_path=None,
        event_name="push", is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]
    for i in range(steps):
        # Leave room in the last step of a growing run, below the per-step limit.
        size = STEP_CHARS * 3 // 4 if growing and i == steps - 1 else STEP_CHARS
        svc.db.upsert_step_log(
            run_id, job_id="build", job_name="Build", step_id=f"s{i}", step_name=f"Step {i}",
            status="running", append_text=_fill(size),
        )
    return run_id


async def main() -> None:
    import uvicorn

    from act_ci.app import create_app
    from act_ci.config import Settings

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--requests", type=int, default=15)
    parser.add_argument("--steps", type=int, nargs="+", default=[1, 5])
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(
            Settings(
                data_dir=Path(tmp), host="127.0.0.1", port=0,
                docker_host="unix:///nonexistent/docker.sock", act_binary="act",
                git_binary="git", docker_binary="docker", master_key_env="bench-master-key-" * 3,
                csrf_secret_env="bench-csrf-secret-" * 3, allow_local_repos=True,
                prune_interval_seconds=0, prune_until="168h", enable_worker=False,
            )
        )
        svc = app.state.service
        svc.create_repo_admin(
            name="bench", git_url="https://github.com/example/bench.git",
            secrets_dict={f"SECRET_{i}": f"not-in-the-log-value-{i:04d}" for i in range(10)},
        )
        repo = svc.db.get_repo_by_name("bench")
        _, token = svc.create_token(name="bench", role="operator")
        bearer = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            await asyncio.sleep(0.01)

        async def measure(label: str, request: list | None, appending: str | None) -> None:
            async def append_output() -> None:
                while True:  # on the event loop, like the runner
                    svc.db.upsert_step_log(
                        appending, job_id="build", job_name="Build", step_id=f"s{steps - 1}",
                        step_name=f"Step {steps - 1}", append_text="x" * 1023 + "\n",
                    )
                    await asyncio.sleep(0.1)

            probe = LoopProbe()
            tasks = [asyncio.create_task(probe.run())]
            if appending:
                tasks.append(asyncio.create_task(append_output()))
            result = {"ms": [], "bytes": 0}
            if request is None:
                await asyncio.sleep(2)
            else:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", CLIENT, str(port), str(args.requests),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                )
                out, _ = await proc.communicate(json.dumps(request).encode())
                if proc.returncode:
                    raise SystemExit(f"client failed for {label}")
                result = json.loads(out)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            lags = sorted(probe.lags_ms)
            worst = statistics.mean(lags[-args.requests:])
            median = f"{statistics.median(result['ms']):.0f}" if result["ms"] else "-"
            size = f"{result['bytes'] / 1048576:.1f}" if result["bytes"] else "-"
            print(f"| {label} | {lags[-1]:.0f} | {worst:.0f} | {median} | {size} |", flush=True)

        print(f"Python {platform.python_version()}, {len(os.sched_getaffinity(0))} CPUs available, "
              f"{args.requests} requests per row\n")
        for steps in args.steps:
            for growing in (False, True):
                run_id = _seed_run(svc, repo, steps, growing=growing)
                appending = run_id if growing else None
                rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "get_run_log", "arguments": {"run_id": run_id}}}
                kind = "adding output" if growing else "no new output"
                print(f"### {steps} step(s) near 2 MiB, {kind}\n")
                print("| Request | Longest pause (ms) | Mean of the "
                      f"{args.requests} longest pauses (ms) | Median response (ms) | MiB |")
                print("| --- | --- | --- | --- | --- |")
                await measure("None (control)", None, appending)
                # What the run page asks for: its details, then every step's log text.
                await measure("Run details", ["GET", f"/admin/api/runs/{run_id}", None, {}], appending)
                wanted = json.dumps([{"job_id": "build", "step_id": f"s{i}", "cursor": None}
                                     for i in range(steps)])
                await measure("Step logs", ["GET", f"/admin/api/runs/{run_id}/logs?"
                                            + urllib.parse.urlencode({"steps": wanted}), None, {}],
                              appending)
                await measure(
                    "REST API", ["GET", f"/api/v1/runs/{run_id}/logs", None, bearer], appending
                )
                await measure("MCP", ["POST", "/mcp", json.dumps(rpc), bearer], appending)
                print()

        server.should_exit = True
        await serving


if __name__ == "__main__":
    import uvloop  # used in production, through uvicorn[standard]

    try:  # the server sets this at startup; older versions don't have it
        from act_ci.log_reads import THREAD_SWITCH_SECONDS
    except ImportError:
        pass
    else:
        sys.setswitchinterval(THREAD_SWITCH_SECONDS)

    uvloop.run(main())
