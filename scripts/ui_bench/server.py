"""Run Act-CI for the harness: temporary data, loopback only, no Docker, no worker.

``BenchServer`` and ``TimingMiddleware`` run in the server process (``child.py``); ``idle_rss``
runs in the harness and reads the server process's memory from ``/proc``.
"""

from __future__ import annotations

import ctypes
import gc
import re
import socket
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from act_ci.cli import KEEP_ALIVE_SECONDS
from act_ci.config import Settings


def bench_settings(data_dir: Path) -> Settings:
    """Settings that can't reach Docker or the network, and never start the runner."""
    return Settings(
        data_dir=data_dir,
        host="127.0.0.1",
        port=0,
        docker_host="unix:///nonexistent/docker.sock",
        act_binary="act",
        git_binary="git",
        docker_binary="docker",
        master_key_env="ui-bench-master-key-0123456789abcdef0123456789",
        csrf_secret_env="ui-bench-csrf-secret-0123456789abcdef012345678",
        allow_local_repos=True,
        prune_interval_seconds=0,
        prune_until="168h",
        enable_worker=False,
        artifacts_max_mb=50,
        artifacts_run_max_mb=10,
    )


REPO_BUILD = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def find_build(explicit: Path | None = None) -> Path:
    """The React build to serve: ``explicit``, else the package's (``static/app``), else the
    repository's ``frontend/dist`` (``npm run build`` in frontend/)."""
    from act_ci import spa

    if explicit is not None:
        return explicit
    if (spa.APP_DIR / "index.html").is_file():
        return spa.APP_DIR
    return REPO_BUILD


def check_build(folder: Path) -> str:
    """The React build's ID. Stops with a clear message when it's missing or damaged."""
    from act_ci import spa

    try:
        return spa.check_packaged_build(folder)
    except spa.BuildError as exc:
        raise SystemExit(f"No usable web interface build: {exc}. Build it: cd frontend && npm ci && npm run build")


def serve_build(app: Any, folder: Path) -> str:
    """Serve the React build in ``folder``; returns its ID (see ``check_build``)."""
    build_id = check_build(folder)
    app.state.spa.dist_dir = folder
    return build_id


@dataclass
class Timing:
    method: str
    path: str
    status: int
    server_ms: float  # request received to last body byte handed to the server
    body_bytes: int
    finished_at: float  # time.perf_counter()


class TimingMiddleware:
    """Records server time and response size of HTTP requests, without changing the app.

    With ``keep`` (regexes), only requests whose path matches one are recorded, so the records
    don't grow with every request the browser makes; at most ``max_records`` are kept.

    Also adds ``Server-Timing: app;dur=<ms to response start>`` so the browser can see it.
    """

    def __init__(self, app: Any, keep: list[str] | None = None, max_records: int = 10_000) -> None:
        self.app = app
        self._keep = [re.compile(p) for p in keep] if keep is not None else None
        self.records: deque[Timing] = deque(maxlen=max_records)
        self._lock = threading.Lock()

    @staticmethod
    def now() -> float:
        """The clock of ``Timing.finished_at``, for ``matching(since=...)``."""
        return time.perf_counter()

    def clear(self) -> None:
        with self._lock:
            self.records.clear()

    def _kept(self, path: str) -> bool:
        return self._keep is None or any(rx.search(path) for rx in self._keep)

    def matching(self, patterns: list[str], since: float = 0.0) -> list[Timing]:
        regexes = [re.compile(p) for p in patterns]
        with self._lock:
            return [
                r for r in self.records
                if r.finished_at >= since and any(rx.search(r.path) for rx in regexes)
            ]

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        state = {"status": 0, "bytes": 0}

        async def timed_send(message: dict) -> None:
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                dur = (time.perf_counter() - start) * 1000
                headers = list(message.get("headers", []))
                headers.append((b"server-timing", f"app;dur={dur:.2f}".encode()))
                message = {**message, "headers": headers}
            elif message["type"] == "http.response.body":
                state["bytes"] += len(message.get("body", b""))
                if not message.get("more_body") and self._kept(scope["path"]):
                    end = time.perf_counter()
                    with self._lock:
                        self.records.append(
                            Timing(scope["method"], scope["path"], state["status"],
                                   (end - start) * 1000, state["bytes"], end)
                        )
            await send(message)

        await self.app(scope, receive, timed_send)


class BenchServer:
    """uvicorn on a free 127.0.0.1 port, in a background thread of the server process."""

    def __init__(self, app: Any, keep: list[str] | None = None) -> None:
        import uvicorn

        self.app = app
        self.timing = TimingMiddleware(app, keep=keep)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._server = uvicorn.Server(
            uvicorn.Config(self.timing, log_level="warning", access_log=False, lifespan="on",
                           timeout_keep_alive=KEEP_ALIVE_SECONDS)
        )
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._sock]}, name="ui-bench-server", daemon=True
        )

    def start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + 20
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("Act-CI didn't start")
            time.sleep(0.02)

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread.ident is not None:  # started
            self._thread.join(timeout=10)
        self._sock.close()


def rss_kib(pid: int | str = "self") -> int:
    """A process's resident memory (Linux), in KiB."""
    with open(f"/proc/{pid}/status", encoding="ascii") as fh:
        for line in fh:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    raise RuntimeError("VmRSS not found")


def collect_garbage() -> bool:
    """Collect garbage and hand freed heap back to the OS. True when ``malloc_trim`` ran.

    Runs in the server process, on the harness's request."""
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        return False
    return True


def idle_rss(pid: int | str = "self", collect: Callable[[], bool] = collect_garbage,
             settle_seconds: float = 3.0, samples: int = 6) -> dict[str, Any]:
    """Have the process collect garbage and trim its heap, wait, then sample its RSS from /proc."""
    trimmed = collect()
    time.sleep(settle_seconds)
    values = []
    for _ in range(samples):
        values.append(rss_kib(pid))
        time.sleep(0.5)
    return {
        "rss_mib_median": round(statistics.median(values) / 1024, 1),
        "rss_mib_samples": [round(v / 1024, 1) for v in values],
        "malloc_trim": trimmed,
    }
