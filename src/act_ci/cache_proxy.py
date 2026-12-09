"""Lets jobs reach the dependency cache without putting the web app on their network.

Jobs run on a separate network from the web app, so they can't reach the admin pages (ACT-23).
This proxy runs in its own small container on one slot's jobs network. It shares a folder with
the web app, and nothing else:

- The web app's cache server listens on a unix socket in that folder. It only serves the cache
  API, and checks each run's token, so the proxy can't be used to reach anything else.
- The proxy passes bytes between jobs and that socket. It never reads or changes them.
- The web app isn't on the jobs network, so it can't find the proxy's address itself. The proxy
  writes it to the folder, and the web app gives jobs a URL with that address.

Run it with ``act-ci-cache-proxy``. Settings:

- ``ACT_CI_CACHE_DIR``: the shared folder (default ``/var/run/actci-cache``).
- ``ACT_CI_CACHE_SLOT``: the slot it serves, from 0 (default 0).
- ``ACT_CI_CACHE_PROXY_PORT``: the port it listens on (default 8756).
- ``ACT_CI_CACHE_PROXY_ADDRESS``: the IPv4 address jobs should use, if the detected one is wrong.

The same proxy also lets jobs upload artifacts (ACT-36). Run it with ``act-ci-artifact-proxy``:
it uses ``slot-<n>-artifacts.sock`` and ``slot-<n>-artifacts.address`` in the same folder, where
the web app passes connections on to act's artifact server for that slot (see
artifact_relay.py). Settings: ``ACT_CI_CACHE_DIR`` (the shared folder),
``ACT_CI_ARTIFACT_PROXY_SLOT`` (default 0), ``ACT_CI_ARTIFACT_PROXY_PORT`` (default 8757) and
``ACT_CI_ARTIFACT_PROXY_ADDRESS``.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import socket
from pathlib import Path

from act_ci.admin_access import default_gateways

logger = logging.getLogger("act_ci.cache_proxy")

DEFAULT_DIR = "/var/run/actci-cache"
DEFAULT_PORT = 8756
DEFAULT_ARTIFACT_PORT = 8757
CACHE = "cache"
ARTIFACTS = "artifacts"
MAX_CONNECTIONS = 128
CONNECT_SECONDS = 5.0
ADDRESS_REFRESH_SECONDS = 60.0
PIECE_BYTES = 256 * 1024


def _stem(slot_index: int, kind: str) -> str:
    if kind == CACHE:
        return f"slot-{slot_index}"
    if kind == ARTIFACTS:
        return f"slot-{slot_index}-artifacts"
    raise ValueError(f"Unknown proxy kind {kind!r}")


def socket_path(folder: Path, slot_index: int, kind: str = CACHE) -> Path:
    return folder / f"{_stem(slot_index, kind)}.sock"


def address_path(folder: Path, slot_index: int, kind: str = CACHE) -> Path:
    return folder / f"{_stem(slot_index, kind)}.address"


def parse_address(text: str) -> str | None:
    """Check an ``IPv4:port`` address that jobs can use. Returns it, or None if it's not valid."""
    host, colon, port = text.strip().rpartition(":")
    if not colon or not port.isascii() or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        return None
    if address.is_unspecified or address.is_loopback or address.is_multicast:
        return None
    return f"{address}:{int(port)}"


def read_address(folder: Path, slot_index: int, kind: str = CACHE) -> str | None:
    """The address the slot's proxy wrote, or None. This reads a file, so don't call it on the
    event loop."""
    try:
        text = address_path(folder, slot_index, kind).read_text(encoding="ascii")[:64]
    except (OSError, UnicodeDecodeError):
        return None
    return parse_address(text)


def detect_address() -> str | None:
    """This container's own address on its network, found without a DNS lookup."""
    for gateway in sorted(default_gateways()):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((str(gateway), 9))  # sends nothing, only picks a route
                found = probe.getsockname()[0]
        except OSError:
            continue
        if parse_address(f"{found}:1") is not None:
            return str(found)
    return None


def write_address(folder: Path, slot_index: int, address: str, kind: str = CACHE) -> None:
    target = address_path(folder, slot_index, kind)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(address + "\n", encoding="ascii")
    os.chmod(temporary, 0o644)
    os.replace(temporary, target)


class CacheProxy:
    def __init__(self, folder: Path, slot_index: int, port: int, kind: str = CACHE) -> None:
        self.folder = folder
        self.slot_index = slot_index
        self.port = port
        self.kind = kind
        socket_path(folder, slot_index, kind)  # checks the kind
        self._active = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active >= MAX_CONNECTIONS:
            writer.close()
            return
        self._active += 1
        try:
            try:
                up_reader, up_writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(
                        str(socket_path(self.folder, self.slot_index, self.kind))
                    ),
                    CONNECT_SECONDS,
                )
            except (OSError, asyncio.TimeoutError):
                return  # the cache (or keeping artifacts) is off, or the web app is restarting
            to_cache = asyncio.create_task(_pipe(reader, up_writer))
            try:
                # The cache server decides when a connection ends: it has its own time limits.
                await _pipe(up_reader, writer)
            finally:
                to_cache.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await to_cache
                up_writer.close()
        finally:
            self._active -= 1
            writer.close()

    async def keep_address(self, configured: str | None) -> None:
        while True:
            address = configured or detect_address()
            if address is None:
                logger.warning(
                    "Can't find this container's address. Set ACT_CI_%s_PROXY_ADDRESS.",
                    "CACHE" if self.kind == CACHE else "ARTIFACT",
                )
            else:
                try:
                    await asyncio.to_thread(
                        write_address,
                        self.folder,
                        self.slot_index,
                        f"{address}:{self.port}",
                        self.kind,
                    )
                except OSError as exc:
                    logger.warning("Can't write the %s address: %s", self.kind, exc)
            await asyncio.sleep(ADDRESS_REFRESH_SECONDS)

    async def serve(self, configured: str | None) -> None:
        server = await asyncio.start_server(self.handle, host="0.0.0.0", port=self.port)
        logger.info(
            "Forwarding %s requests on port %s for slot %s", self.kind, self.port, self.slot_index
        )
        async with server:
            await asyncio.gather(server.serve_forever(), self.keep_address(configured))


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(PIECE_BYTES):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (OSError, RuntimeError):
        pass


def main() -> None:
    _main(CACHE, "ACT_CI_CACHE_SLOT", "ACT_CI_CACHE_PROXY_PORT", "ACT_CI_CACHE_PROXY_ADDRESS")


def artifact_main() -> None:
    """``act-ci-artifact-proxy``: lets jobs upload artifacts to act's artifact server (ACT-36)."""
    _main(
        ARTIFACTS,
        "ACT_CI_ARTIFACT_PROXY_SLOT",
        "ACT_CI_ARTIFACT_PROXY_PORT",
        "ACT_CI_ARTIFACT_PROXY_ADDRESS",
    )


def proxy_from_env(
    kind: str, slot_var: str, port_var: str, address_var: str
) -> tuple[CacheProxy, str | None]:
    folder = Path(os.environ.get("ACT_CI_CACHE_DIR", "").strip() or DEFAULT_DIR)
    default_port = DEFAULT_PORT if kind == CACHE else DEFAULT_ARTIFACT_PORT
    slot_index = int(os.environ.get(slot_var, "").strip() or 0)
    port = int(os.environ.get(port_var, "").strip() or default_port)
    raw = os.environ.get(address_var, "").strip()
    configured = None
    if raw:
        if parse_address(f"{raw}:{port}") is None:
            raise SystemExit(f"{address_var} must be an IPv4 address jobs can reach.")
        configured = raw
    if slot_index < 0 or not 0 < port < 65536:
        raise SystemExit(f"{slot_var} or {port_var} isn't valid.")
    return CacheProxy(folder, slot_index, port, kind), configured


def _main(kind: str, slot_var: str, port_var: str, address_var: str) -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
    )
    proxy, configured = proxy_from_env(kind, slot_var, port_var, address_var)
    asyncio.run(proxy.serve(configured))


if __name__ == "__main__":
    main()
