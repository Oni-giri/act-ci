"""Client for the sidecar's private cgroup v2 helper and host RAM probe.

The sidecar runs a small POSIX ``/bin/sh`` helper over a private control volume
(``/var/run/actci-ctl``) that job containers never mount. The helper allowlists
only five operations on ``/sys/fs/cgroup/actci-run``:
``ping``, ``configure``, ``stats``, ``kill``, and ``reset``.
"""

from __future__ import annotations

import asyncio
import errno
import math
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

MEASUREMENT_SOURCE_CGROUP_V2 = "cgroup_v2"
CPU_PERIOD_US = 100_000
MAX_FIFO_LINE_BYTES = 512


class CgroupCtlError(RuntimeError):
    """Raised when the sidecar cgroup helper is unreachable or returns an error."""


@dataclass(frozen=True)
class CgroupStats:
    memory_current_bytes: int
    memory_peak_bytes: int
    oom_events: int
    oom_kill_count: int
    cpu_usage_usec: int
    memory_max: str
    memory_swap_max: str
    cpu_max: str

    @property
    def cpu_seconds(self) -> float:
        return round(max(0, self.cpu_usage_usec) / 1_000_000.0, 2)

    @property
    def oom_killed(self) -> bool:
        return self.oom_kill_count > 0


class CgroupCtlClient:
    """Talks to one sidecar's private ``/var/run/actci-ctl`` directory."""

    def __init__(self, ctl_dir: Path, *, default_timeout: float = 10.0) -> None:
        self.ctl_dir = Path(ctl_dir)
        self.fifo_path = self.ctl_dir / "req.fifo"
        self.default_timeout = float(default_timeout)

    def _call_sync(self, *parts: str, timeout: float | None = None) -> dict[str, str]:
        if not parts:
            raise CgroupCtlError("Cgroup helper command must not be empty")
        for part in parts:
            if not part or any(ch.isspace() or ord(ch) < 32 or ord(ch) > 126 for ch in part):
                raise CgroupCtlError(f"Invalid cgroup helper command argument: {part!r}")
        wait_timeout = self.default_timeout if timeout is None else float(timeout)
        if not self.fifo_path.exists():
            raise CgroupCtlError(f"Cgroup helper FIFO not found: {self.fifo_path}")

        req_id = uuid.uuid4().hex[:16]
        resp_path = self.ctl_dir / f"resp.{req_id}"
        line = (" ".join([req_id, *parts]) + "\n").encode("ascii")
        if len(line) > MAX_FIFO_LINE_BYTES:
            raise CgroupCtlError(
                f"Cgroup helper request exceeds {MAX_FIFO_LINE_BYTES} bytes"
            )

        try:
            fd = os.open(str(self.fifo_path), os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                raise CgroupCtlError(
                    f"Sidecar cgroup helper is not listening on {self.fifo_path}"
                ) from exc
            raise CgroupCtlError(f"Failed to open {self.fifo_path}: {exc}") from exc

        try:
            written = os.write(fd, line)
            if written != len(line):
                raise CgroupCtlError("Short write to cgroup helper FIFO")
        except OSError as exc:
            raise CgroupCtlError(f"Failed writing to {self.fifo_path}: {exc}") from exc
        finally:
            os.close(fd)

        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            if resp_path.exists():
                try:
                    raw = resp_path.read_text(encoding="utf-8")
                finally:
                    try:
                        resp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                parsed: dict[str, str] = {}
                for row in raw.splitlines():
                    if "=" in row:
                        k, v = row.split("=", 1)
                        parsed[k.strip()] = v.strip()
                if parsed.get("ok") != "1":
                    raise CgroupCtlError(
                        f"Cgroup helper rejected command {parts[0]!r}: {parsed}"
                    )
                return parsed
            time.sleep(0.02)

        raise CgroupCtlError(
            f"Timed out after {wait_timeout:.1f}s waiting for cgroup helper response to {parts[0]!r}"
        )

    async def ping(self, *, timeout: float = 3.0) -> bool:
        await asyncio.to_thread(self._call_sync, "ping", timeout=timeout)
        return True

    async def configure(
        self,
        *,
        ram_mb: int,
        cpus: float,
        timeout: float | None = None,
    ) -> dict[str, str]:
        if isinstance(ram_mb, bool) or isinstance(cpus, bool):
            raise CgroupCtlError("ram_mb and cpus must be numeric")
        cpus_val = float(cpus)
        if not math.isfinite(cpus_val) or cpus_val <= 0:
            raise CgroupCtlError(f"Invalid cpus value for cgroup configure: {cpus!r}")
        ram_bytes = max(1, int(ram_mb)) * 1024 * 1024
        cpu_quota_us = max(1000, int(round(cpus_val * CPU_PERIOD_US)))
        return await asyncio.to_thread(
            self._call_sync,
            "configure",
            str(ram_bytes),
            str(cpu_quota_us),
            str(CPU_PERIOD_US),
            timeout=timeout,
        )

    async def stats(self, *, timeout: float | None = None) -> CgroupStats:
        raw = await asyncio.to_thread(self._call_sync, "stats", timeout=timeout)
        return CgroupStats(
            memory_current_bytes=int(raw.get("memory_current") or 0),
            memory_peak_bytes=int(raw.get("memory_peak") or 0),
            oom_events=int(raw.get("oom") or 0),
            oom_kill_count=int(raw.get("oom_kill") or 0),
            cpu_usage_usec=int(raw.get("cpu_usage_usec") or 0),
            memory_max=raw.get("memory_max", "max"),
            memory_swap_max=raw.get("memory_swap_max", "max"),
            cpu_max=raw.get("cpu_max", "max 100000"),
        )

    async def kill(self, *, timeout: float | None = None) -> None:
        await asyncio.to_thread(self._call_sync, "kill", timeout=timeout)

    async def reset(self, *, timeout: float | None = None) -> dict[str, str]:
        return await asyncio.to_thread(self._call_sync, "reset", timeout=timeout)


def read_host_available_ram_mb(meminfo_path: Path = Path("/proc/meminfo")) -> int | None:
    """Read Linux ``MemAvailable`` (in MiB) from ``/proc/meminfo``.

    Returns ``None`` if ``/proc/meminfo`` is unavailable or unreadable (for
    example on non-Linux hosts), so callers treat it as an optional extra guard.
    """
    try:
        text = meminfo_path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    kb = int(parts[1])
                    return max(0, kb // 1024)
                except ValueError:
                    return None
    return None
