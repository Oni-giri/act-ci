"""Decides who can open the admin pages when no admin password is set.

Workflow jobs can connect to Act-CI over the container network, so a connection alone doesn't show
that a request came from the admin. Without a password, the admin pages only accept requests:

- from a proxy listed in ``ACT_CI_LOGIN_PROXIES``, which checks logins itself, as Umbrel does, or
- sent directly from the same computer, to a local host name, without passing through a proxy.

The decision uses the real address of the connection. Clients can put anything in headers, so
headers can only make the decision stricter, never more open.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import struct
from dataclasses import dataclass
from pathlib import Path

from starlette.requests import Request

logger = logging.getLogger("act_ci.admin_access")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

GATEWAY = "gateway"
ROUTE_FILE = Path("/proc/net/route")
LOCAL_HOST_NAMES = frozenset({"localhost"})

# A proxy on this computer can pass on requests from jobs or other computers. Proxies usually add
# at least one of these.
FORWARDING_HEADERS = (
    "forwarded",
    "via",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-forwarded-server",
    "x-real-ip",
    "x-original-forwarded-for",
    "true-client-ip",
    "cf-connecting-ip",
    "tailscale-user-login",
)

REFUSED_MESSAGE = (
    "For security, Act-CI's admin pages are only open to direct connections from the same "
    "computer, for example http://localhost:8755. To open them any other way, set "
    "ACT_CI_ADMIN_PASSWORD and restart Act-CI. If a proxy already checks logins, you can "
    "list its address in ACT_CI_LOGIN_PROXIES instead."
)


def parse_login_proxies(value: str) -> tuple[str, ...]:
    """Parse a comma-separated list of IP addresses, networks, or the word ``gateway``."""
    entries = []
    for entry in (part.strip() for part in value.split(",")):
        if not entry:
            continue
        if entry.lower() == GATEWAY:
            entries.append(GATEWAY)
            continue
        try:
            network = ipaddress.ip_network(entry)
        except ValueError as exc:
            raise RuntimeError(
                f"ACT_CI_LOGIN_PROXIES has an invalid entry: {entry!r}. Use IP addresses, "
                f"networks such as 10.0.0.0/24, or {GATEWAY!r}."
            ) from exc
        if network.prefixlen == 0:
            raise RuntimeError(
                "ACT_CI_LOGIN_PROXIES can't include every address, because anyone could then "
                "open the admin pages without a login."
            )
        entries.append(str(network))
    return tuple(entries)


def parse_ip(value: str | None) -> IPAddress | None:
    try:
        address = ipaddress.ip_address((value or "").partition("%")[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def default_gateways() -> frozenset[IPAddress]:
    """This computer's default gateways.

    In a container, the gateway is the computer running it, so connections through a port that's
    only published on that computer come from this address. Job connections come from the
    sidecar's address instead.
    """
    gateways: set[IPAddress] = set()
    try:
        for line in ROUTE_FILE.read_text(encoding="ascii").splitlines()[1:]:
            fields = line.split()
            # A default route has destination and mask 0, and the "gateway" flag (2).
            if len(fields) >= 8 and fields[1] == fields[7] == "00000000":
                if int(fields[3], 16) & 2:
                    packed = struct.pack("=I", int(fields[2], 16))
                    gateways.add(ipaddress.IPv4Address(socket.inet_ntoa(packed)))
    except (OSError, ValueError, struct.error) as exc:
        logger.warning("Could not read the default gateway: %s", exc)
    return frozenset(gateways)


@dataclass(frozen=True)
class AdminAccess:
    login_proxies: tuple[str, ...] = ()

    def is_login_proxy(self, peer: IPAddress) -> bool:
        for entry in self.login_proxies:
            if entry == GATEWAY:
                if peer in default_gateways():
                    return True
            elif peer in ipaddress.ip_network(entry):
                return True
        return False

    def allowed_without_password(self, request: Request) -> bool:
        peer = peer_address(request)
        if peer is None:
            return False
        if self.is_login_proxy(peer):
            return True
        return (
            is_this_computer(peer)
            and not any(name in request.headers for name in FORWARDING_HEADERS)
            and _has_local_host(request)
        )


def peer_address(request: Request) -> IPAddress | None:
    """The real address of the connection. cli.py stops uvicorn replacing it with a header."""
    return parse_ip(request.client.host if request.client else None)


def is_this_computer(peer: IPAddress) -> bool:
    return peer.is_loopback or peer in default_gateways()


def _has_local_host(request: Request) -> bool:
    """Also stops other websites reaching the admin pages with DNS rebinding."""
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    host = hosts[0].strip().lower()
    if host.startswith("["):
        name, bracket, port = host[1:].partition("]")
        if not bracket or (port and not _is_port(port)):
            return False
    else:
        name, colon, port = host.partition(":")
        if colon and not _is_port(":" + port):
            return False
    if name in LOCAL_HOST_NAMES:
        return True
    address = parse_ip(name)
    return address is not None and address.is_loopback


def _is_port(text: str) -> bool:
    return text.startswith(":") and text[1:].isascii() and text[1:].isdigit()
