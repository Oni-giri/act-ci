"""Which networks workflow jobs may reach.

Each Docker sidecar in the Compose files blocks jobs from private networks, the tailnet, link-local
addresses and cloud metadata addresses, with firewall rules it sets up when it starts. Admins can
allow some of those networks for the whole server (``ACT_CI_JOB_ALLOWED_NETWORKS``) or for one
repository. Before each run, Act-CI writes the run's allowed networks to a folder the sidecar
shares with it, and waits until the sidecar says it has applied them.

A run that uses the dependency cache (ACT-11) also gets one exception for the cache's address and
TCP port only, such as its slot's cache proxy on the jobs network, so jobs can reach the cache
without the admin allowing a whole private network.

The folder is ``egress`` next to the sidecar's Docker socket. If it doesn't exist, the sidecar has
no firewall (an older Compose file, or a Docker host that isn't a sidecar), and nothing is applied.
Fork pull request runs (ACT-3) then fail without starting: they only run behind a firewall.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
import secrets
import urllib.parse
from collections.abc import Iterable
from pathlib import Path

# The same lists as FW4 and FW6 in the Compose files' sidecar scripts.
BLOCKED_NETWORKS_V4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",  # carrier-grade NAT, and Tailscale's tailnet addresses
    "127.0.0.0/8",
    "169.254.0.0/16",  # link-local, including cloud metadata at 169.254.169.254
    "172.16.0.0/12",
    "192.168.0.0/16",
)
BLOCKED_NETWORKS_V6 = (
    "::/128",
    "::1/128",
    "::ffff:0:0/96",  # IPv4 addresses written as IPv6
    "fc00::/7",  # unique local, including fd00:ec2::254 and Tailscale's fd7a:115c:a1e0::/48
    "fe80::/10",  # link-local
    "fec0::/10",
)

MAX_NETWORKS = 64
APPLY_TIMEOUT_SECONDS = 20.0


class JobNetworkError(RuntimeError):
    pass


def parse_networks(text: str | Iterable[str], *, limit: int = MAX_NETWORKS) -> list[str]:
    """Parse IP addresses and networks separated by commas, spaces or new lines.

    Returns them normalized, sorted and without duplicates. Raises ValueError for anything else.
    """
    parts = text.replace(",", " ").split() if isinstance(text, str) else list(text)
    found: set[ipaddress.IPv4Network | ipaddress.IPv6Network] = set()
    for part in parts:
        part = part.strip()
        if not part:
            continue
        try:
            found.add(ipaddress.ip_network(part, strict=False))
        except ValueError as exc:
            raise ValueError(f"'{part}' isn't an IP address or network") from exc
    if len(found) > limit:
        raise ValueError(f"At most {limit} allowed networks")
    ordered = sorted(found, key=lambda n: (n.version, n.network_address, n.prefixlen))
    return [str(n) for n in ordered]


def tcp_endpoint_of(url: str | None) -> str | None:
    """``IPv4:port`` of an http URL whose host is a private IPv4 address the firewall blocks.

    Returns None for anything else: such URLs either need no exception or can't get one.
    """
    if not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = parts.hostname, parts.port
        address = ipaddress.IPv4Address(host or "")
    except ValueError:
        return None
    if parts.scheme != "http" or port is None or not 0 < port < 65536:
        return None
    blocked = any(address in ipaddress.ip_network(n) for n in BLOCKED_NETWORKS_V4)
    return f"{address}:{port}" if blocked else None


def firewall_dir(docker_host: str) -> Path | None:
    """The folder shared with the sidecar, next to its Docker socket."""
    if not docker_host.startswith("unix://"):
        return None
    return Path(docker_host[len("unix://") :]).parent / "egress"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


async def apply_allowed_networks(
    docker_host: str,
    networks: list[str],
    *,
    tcp_endpoints: Iterable[str] = (),
    timeout: float = APPLY_TIMEOUT_SECONDS,
    poll_seconds: float = 0.2,
) -> bool:
    """Make the sidecar allow exactly these networks. Returns False if it has no firewall.

    ``tcp_endpoints`` are ``IPv4:port`` pairs jobs may also reach, on that TCP port only.

    Raises JobNetworkError if the sidecar doesn't confirm in time, so the run doesn't start with
    rules it didn't ask for.
    """
    endpoints = sorted({_check_endpoint(e) for e in tcp_endpoints})
    folder = firewall_dir(docker_host)
    if folder is None or not folder.is_dir():
        return False
    body = "".join(f"{n}\n" for n in networks) + "".join(f"tcp {e}\n" for e in endpoints)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    applied = folder / "applied"
    if _read(applied).startswith(f"ok {digest} "):
        return True
    # A new value each time, so the sidecar applies the list again even if it hasn't changed.
    nonce = secrets.token_hex(8)
    tmp = folder / f".allow.{os.getpid()}.tmp"
    try:
        tmp.write_text(f"{body}token {digest} {nonce}\n", encoding="utf-8")
        os.replace(tmp, folder / "allow")
    except OSError as exc:
        raise JobNetworkError(f"Couldn't give the sidecar the job network rules: {exc}") from exc
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        result = _read(applied)
        if result == f"ok {digest} {nonce}":
            return True
        if result == f"failed {digest} {nonce}":
            raise JobNetworkError("The Docker sidecar couldn't apply the job network rules")
        if loop.time() >= deadline:
            raise JobNetworkError(
                "The Docker sidecar didn't apply the job network rules in time. If you went back "
                f"to an older Compose file, delete {folder} in the sidecar's shared volume."
            )
        await asyncio.sleep(poll_seconds)


def _check_endpoint(endpoint: str) -> str:
    host, colon, port = endpoint.rpartition(":")
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        address = None
    if not colon or address is None or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"'{endpoint}' isn't an IPv4 address and TCP port")
    return f"{address}:{int(port)}"
