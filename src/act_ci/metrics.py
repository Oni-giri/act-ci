"""Sampled RAM and CPU measurement via the isolated sidecar's Docker Engine API.

Uses the sidecar's existing Docker socket/TCP API without any additional
privileges. Values are explicitly labelled ``sampled_docker_stats`` because
periodic container sampling can miss short spikes and Docker build processes.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

logger = logging.getLogger("act_ci.metrics")

MEASUREMENT_SOURCE_SAMPLED = "sampled_docker_stats"


def parse_docker_container_stats(payload: dict[str, Any]) -> tuple[int, float, int]:
    """Extract ``(ram_bytes, cpu_percent, total_cpu_ns)`` from Docker stats JSON.

    Follows Docker CLI's working-set memory calculation (subtracting page cache
    when present for both cgroup v2 ``inactive_file`` and cgroup v1
    ``total_inactive_file`` / ``cache``).
    """
    mem_stats = payload.get("memory_stats") or {}
    usage = int(mem_stats.get("usage") or 0)
    details = mem_stats.get("stats") or {}
    if "inactive_file" in details:
        cache = int(details.get("inactive_file") or 0)
    elif "total_inactive_file" in details:
        cache = int(details.get("total_inactive_file") or 0)
    else:
        cache = int(details.get("cache") or 0)
    ram_bytes = max(0, usage - cache) if usage >= cache else max(0, usage)

    cpu_stats = payload.get("cpu_stats") or {}
    precpu_stats = payload.get("precpu_stats") or {}
    cpu_usage = cpu_stats.get("cpu_usage") or {}
    pre_cpu_usage = precpu_stats.get("cpu_usage") or {}

    total_cpu_ns = max(0, int(cpu_usage.get("total_usage") or 0))
    pre_total_ns = max(0, int(pre_cpu_usage.get("total_usage") or 0))
    sys_usage = int(cpu_stats.get("system_cpu_usage") or 0)
    pre_sys_usage = int(precpu_stats.get("system_cpu_usage") or 0)

    cpu_delta = total_cpu_ns - pre_total_ns
    sys_delta = sys_usage - pre_sys_usage

    percpu = cpu_usage.get("percpu_usage") or []
    online_cpus = int(cpu_stats.get("online_cpus") or len(percpu) or 1)
    if cpu_delta > 0 and sys_delta > 0:
        cpu_percent = round((cpu_delta / sys_delta) * online_cpus * 100.0, 2)
    else:
        cpu_percent = 0.0

    return ram_bytes, cpu_percent, total_cpu_ns


def _container_name_and_image(container: dict[str, Any]) -> tuple[str, str]:
    """Return ``(name, image)`` from one entry of Docker's ``/containers/json`` list."""
    names = container.get("Names")
    name = ""
    if isinstance(names, list) and names:
        name = str(names[0] or "").lstrip("/")
    if not name:
        name = str(container.get("Id") or "")[:12]
    return name, str(container.get("Image") or "")


def build_docker_http_client(docker_host: str, *, timeout: float = 5.0) -> httpx.AsyncClient:
    """Create an AsyncClient talking to a unix:// or tcp:// Docker Engine API."""
    host = (docker_host or "").strip()
    if host.startswith("unix://"):
        uds_path = host[len("unix://") :]
        transport = httpx.AsyncHTTPTransport(uds=uds_path)
        return httpx.AsyncClient(
            transport=transport,
            base_url="http://docker",
            timeout=timeout,
        )
    if host.startswith("tcp://"):
        base_url = "http://" + host[len("tcp://") :]
        return httpx.AsyncClient(base_url=base_url, timeout=timeout)
    if host.startswith(("http://", "https://")):
        return httpx.AsyncClient(base_url=host, timeout=timeout)
    raise ValueError(f"Unsupported docker_host scheme for stats sampling: {docker_host!r}")


@dataclass
class ContainerPeak:
    """Sampled peaks of one container during a run.

    RAM is Docker's working-set figure (usage minus inactive page cache), like ``docker stats``.
    """

    container_id: str
    name: str = ""
    image: str = ""
    peak_ram_bytes: int = 0
    peak_cpu_percent: float = 0.0


@dataclass
class SampledRunMetrics:
    peak_ram_bytes: int | None = None
    peak_cpu_percent: float | None = None
    cpu_seconds: float | None = None
    sample_count: int = 0
    oom_killed: bool = False
    measurement_source: str = MEASUREMENT_SOURCE_SAMPLED
    containers: dict[str, ContainerPeak] = field(default_factory=dict)
    _container_max_cpu_ns: dict[str, int] = field(default_factory=dict, repr=False)

    def record_tick(
        self,
        readings: list[tuple[str, int, float, int]],
        container_info: dict[str, tuple[str, str]] | None = None,
    ) -> bool:
        """Aggregate one simultaneous sample across all running containers on the slot.

        ``container_info`` maps a container ID to its ``(name, image)``.
        """
        if not readings:
            return False
        tick_ram = sum(r[1] for r in readings)
        tick_cpu = round(sum(r[2] for r in readings), 2)
        if self.peak_ram_bytes is None or tick_ram > self.peak_ram_bytes:
            self.peak_ram_bytes = tick_ram
        if self.peak_cpu_percent is None or tick_cpu > self.peak_cpu_percent:
            self.peak_cpu_percent = tick_cpu

        for cid, ram, cpu_pct, total_ns in readings:
            prev = self._container_max_cpu_ns.get(cid, 0)
            if total_ns > prev:
                self._container_max_cpu_ns[cid] = total_ns
            peak = self.containers.get(cid)
            if peak is None:
                name, image = (container_info or {}).get(cid, ("", ""))
                peak = ContainerPeak(container_id=cid, name=name, image=image)
                self.containers[cid] = peak
            peak.peak_ram_bytes = max(peak.peak_ram_bytes, ram)
            peak.peak_cpu_percent = max(peak.peak_cpu_percent, round(cpu_pct, 2))

        total_ns_all = sum(self._container_max_cpu_ns.values())
        self.cpu_seconds = round(total_ns_all / 1_000_000_000.0, 2)
        self.sample_count += 1
        return True


class DockerStatsSampler:
    """Polls running containers on a slot's sidecar daemon and tracks sampled peaks."""

    def __init__(
        self,
        docker_host: str,
        *,
        interval_seconds: float = 2.0,
        on_sample: Callable[[SampledRunMetrics], None] | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.docker_host = docker_host
        self.interval_seconds = max(0.2, float(interval_seconds))
        self.on_sample = on_sample
        self._client_factory = client_factory
        self.metrics = SampledRunMetrics()

    def _make_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return build_docker_http_client(self.docker_host, timeout=5.0)

    async def _fetch_container_stats(
        self, client: httpx.AsyncClient, container_id: str
    ) -> tuple[str, int, float, int] | None:
        try:
            resp = await client.get(
                f"/containers/{container_id}/stats",
                params={"stream": "false"},
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
            if not isinstance(payload, dict):
                return None
            ram_bytes, cpu_pct, total_ns = parse_docker_container_stats(payload)
            return container_id, ram_bytes, cpu_pct, total_ns
        except Exception:
            return None

    async def sample_once(self, client: httpx.AsyncClient) -> bool:
        try:
            list_resp = await client.get("/containers/json")
            if list_resp.status_code != 200:
                return False
            containers = list_resp.json()
            if not isinstance(containers, list) or not containers:
                return False
            ids = [
                str(c.get("Id") or "")
                for c in containers
                if isinstance(c, dict) and c.get("Id")
            ]
            container_info = {
                str(c["Id"]): _container_name_and_image(c)
                for c in containers
                if isinstance(c, dict) and c.get("Id")
            }
            if not ids:
                return False
            results = await asyncio.gather(
                *(self._fetch_container_stats(client, cid) for cid in ids),
                return_exceptions=True,
            )
            readings = [
                r
                for r in results
                if isinstance(r, tuple) and len(r) == 4
            ]
            updated = self.metrics.record_tick(readings, container_info)
            if updated and self.on_sample is not None:
                try:
                    self.on_sample(self.metrics)
                except Exception:
                    logger.debug("on_sample callback failed", exc_info=True)
            return updated
        except Exception:
            logger.debug("Docker stats sample failed for %s", self.docker_host, exc_info=True)
            return False

    async def run_until_stopped(self, stop_event: asyncio.Event) -> SampledRunMetrics:
        try:
            async with self._make_client() as client:
                while not stop_event.is_set():
                    await self.sample_once(client)
                    try:
                        await asyncio.wait_for(
                            stop_event.wait(), timeout=self.interval_seconds
                        )
                    except asyncio.TimeoutError:
                        continue
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "Docker stats sampler unavailable for %s", self.docker_host, exc_info=True
            )
        return self.metrics
