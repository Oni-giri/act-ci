"""Start and drive the Act-CI server process (child.py) from the harness."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from .seed import LiveStep
from .server import Timing

REPO = Path(__file__).resolve().parents[2]


class ServerProcess:
    """Act-CI in its own fresh interpreter, seeded and serving on a free 127.0.0.1 port.

    ``keep`` lists the request path regexes whose timings the server keeps (the live-update
    polls); others aren't recorded.
    """

    def __init__(self, *, app_factory: str, runs: int, grow_chars: int, grow_interval: float,
                 keep: list[str], start_timeout: float = 600) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(REPO), str(REPO / "src"), env.get("PYTHONPATH", "")) if p
        )
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "scripts.ui_bench.child", "--app-factory", app_factory,
             "--runs", str(runs), "--grow-chars", str(grow_chars),
             "--grow-interval", str(grow_interval), "--keep", json.dumps(keep)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=REPO, env=env, text=True,
            encoding="utf-8", bufsize=1,
        )
        try:
            ready = self._read()
        except BaseException:
            self.kill()
            raise
        self.pid: int = ready["pid"]
        self.port: int = ready["port"]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.ids: dict[str, str] = ready["ids"]
        self.counts: dict[str, int] = ready["counts"]
        self.seed_seconds: float = ready["seed_seconds"]
        self.live_steps = [LiveStep(**s) for s in ready["live_steps"]]
        self.timing = RemoteTiming(self)
        self.appended_chars = 0

    def _read(self) -> dict[str, Any]:
        assert self._proc.stdout is not None
        line = self._proc.stdout.readline()
        if not line:
            raise RuntimeError(f"the Act-CI server process exited (code {self._proc.wait()})")
        msg = json.loads(line)
        if not msg.pop("ok"):
            raise RuntimeError(f"Act-CI server process: {msg['error']}")
        return msg

    def call(self, cmd: str, **args: Any) -> dict[str, Any]:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps({"cmd": cmd, **args}) + "\n")
        self._proc.stdin.flush()
        return self._read()

    # ---- what the harness needs ----

    def collect(self) -> bool:
        """Garbage collection and ``malloc_trim`` in the server process; True when trimmed."""
        return self.call("collect")["malloc_trim"]

    def grower_start(self) -> None:
        self.call("grower_start")

    def grower_stop(self) -> None:
        self.appended_chars = self.call("grower_stop")["appended_chars"]

    def top_up(self, step: LiveStep, target_chars: int) -> None:
        self.call("top_up", step=self.live_steps.index(step), target_chars=target_chars)

    def step_chars(self, step: LiveStep) -> int:
        return self.call("step_chars", step=self.live_steps.index(step))["chars"]

    def stop(self) -> None:
        if self._proc.poll() is None:
            try:
                self.grower_stop()
                self.call("stop")
                self._proc.wait(timeout=30)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                self.kill()

    def kill(self) -> None:
        if self._proc.poll() is None:
            self._proc.kill()
            self._proc.wait()


class RemoteTiming:
    """``TimingMiddleware.now()`` and ``matching()`` of the server process."""

    def __init__(self, server: ServerProcess) -> None:
        self._server = server

    def now(self) -> float:
        return self._server.call("now")["now"]

    def matching(self, patterns: list[str], since: float = 0.0) -> list[Timing]:
        records = self._server.call("timings", patterns=patterns, since=since)["records"]
        return [Timing(**r) for r in records]
