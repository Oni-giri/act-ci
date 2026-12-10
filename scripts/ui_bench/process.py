"""Start and drive the Act-CI processes (child.py) from the harness."""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .seed import LiveStep
from .server import Timing

REPO = Path(__file__).resolve().parents[2]


def _absolute_factory(spec: str) -> str:
    """A ``file.py:callable`` factory relative to the harness's folder, made absolute (the
    processes run in the repository root)."""
    target, sep, name = spec.rpartition(":")
    if sep and target.endswith(".py"):
        return f"{Path(target).resolve()}:{name}"
    return spec


class ServerProcess:
    """Act-CI in its own fresh interpreter, serving seeded data on a free 127.0.0.1 port.

    The data is seeded first by another short-lived process, so seeding leaves nothing in the
    server's memory. ``keep`` lists the request path regexes whose timings the server keeps (the
    live-update polls); others aren't recorded.
    """

    def __init__(self, *, app_factory: str, runs: int, grow_chars: int, grow_interval: float,
                 keep: list[str], build: Path | None = None, start_timeout: float = 600,
                 call_timeout: float = 300) -> None:
        self.call_timeout = call_timeout
        self.appended_chars = 0
        self._proc: subprocess.Popen[str] | None = None
        self._tmp = tempfile.TemporaryDirectory(prefix="act-ci-ui-bench-")
        try:
            data_dir = Path(self._tmp.name) / "data"
            factory = _absolute_factory(app_factory)
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(
                p for p in (str(REPO), str(REPO / "src"), env.get("PYTHONPATH", "")) if p
            )
            base = [sys.executable, "-m", "scripts.ui_bench.child", "--app-factory", factory,
                    "--data-dir", str(data_dir)]
            seeding = subprocess.run(
                [*base, "--seed-only", "--runs", str(runs)], stdout=subprocess.PIPE, cwd=REPO,
                env=env, text=True, encoding="utf-8", timeout=start_timeout, check=False,
            )
            seeded = self._parse((seeding.stdout.strip().splitlines() or [""])[-1],
                                 f"seeding exited with code {seeding.returncode}")
            seed_file = Path(self._tmp.name) / "seed.json"
            seed_file.write_text(json.dumps(seeded), encoding="utf-8")
            self.ids: dict[str, str] = seeded["ids"]
            self.counts: dict[str, int] = seeded["counts"]
            self.seed_seconds: float = seeded["seed_seconds"]
            self.live_steps = [LiveStep(**s) for s in seeded["live_steps"]]

            served = ["--build", str(Path(build).resolve())] if build is not None else []
            self._proc = subprocess.Popen(
                [*base, "--seed-result", str(seed_file), "--grow-chars", str(grow_chars),
                 "--grow-interval", str(grow_interval), "--keep", json.dumps(keep), *served],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=REPO, env=env, text=True,
                encoding="utf-8", bufsize=1,
                # Ctrl-C stops the harness, which then stops the server in order.
                start_new_session=True,
            )
            ready = self._read(start_timeout)
            self.pid: int = ready["pid"]
            self.port: int = ready["port"]
        except BaseException:
            self.kill()
            raise
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.timing = RemoteTiming(self)

    @staticmethod
    def _parse(line: str, gone: str) -> dict[str, Any]:
        if not line:
            raise RuntimeError(f"Act-CI process: {gone}")
        msg = json.loads(line)
        if not msg.pop("ok"):
            raise RuntimeError(f"Act-CI process: {msg['error']}")
        return msg

    def _read(self, timeout: float) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdout is not None
        ready, _, _ = select.select([self._proc.stdout], [], [], timeout)
        if not ready:
            raise TimeoutError(f"the Act-CI server process didn't answer in {timeout:.0f} s")
        line = self._proc.stdout.readline()
        return self._parse(line, "the server process exited"
                           f" (code {self._proc.poll() if line else self._proc.wait()})")

    def call(self, cmd: str, **args: Any) -> dict[str, Any]:
        """Send a command and wait for its reply. A command that fails with an error from the
        server leaves it usable; anything else (timeout, interrupt, broken pipe) kills it, so a
        late reply can't be taken for the next command's."""
        if self._proc is None or self._proc.poll() is not None or self._proc.stdin is None:
            raise RuntimeError("the Act-CI server process isn't running")
        try:
            self._proc.stdin.write(json.dumps({"cmd": cmd, **args}) + "\n")
            self._proc.stdin.flush()
            return self._read(self.call_timeout)
        except RuntimeError as exc:
            if "process exited" in str(exc):
                self.kill()
            raise
        except BaseException:
            self.kill()
            raise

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
        try:
            if self._proc is not None and self._proc.poll() is None:
                self.grower_stop()
                self.call("stop")
                self._proc.wait(timeout=30)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired):
            pass
        finally:
            self.kill()

    def kill(self) -> None:
        """Make sure the server process is gone, and remove the data."""
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.kill()
                self._proc.wait()
            for pipe in (self._proc.stdin, self._proc.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        self._tmp.cleanup()


class RemoteTiming:
    """``TimingMiddleware.now()`` and ``matching()`` of the server process."""

    def __init__(self, server: ServerProcess) -> None:
        self._server = server

    def now(self) -> float:
        return self._server.call("now")["now"]

    def matching(self, patterns: list[str], since: float = 0.0) -> list[Timing]:
        records = self._server.call("timings", patterns=patterns, since=since)["records"]
        return [Timing(**r) for r in records]
