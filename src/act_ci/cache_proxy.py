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
MAX_CONNECTIONS = 128
CONNECT_SECONDS = 5.0
ADDRESS_REFRESH_SECONDS = 60.0
PIECE_BYTES = 256 * 1024


def socket_path(folder: Path, slot_index: int) -> Path:
    return folder / f"slot-{slot_index}.sock"


def address_path(folder: Path, slot_index: int) -> Path:
    return folder / f"slot-{slot_index}.address"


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


def read_address(folder: Path, slot_index: int) -> str | None:
    """The address the slot's proxy wrote, or None. This reads a file, so don't call it on the
    event loop."""
    try:
        text = address_path(folder, slot_index).read_text(encoding="ascii")[:64]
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


def write_address(folder: Path, slot_index: int, address: str) -> None:
    target = address_path(folder, slot_index)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(address + "\n", encoding="ascii")
    os.chmod(temporary, 0o644)
    os.replace(temporary, target)


class CacheProxy:
    def __init__(self, folder: Path, slot_index: int, port: int) -> None:
        self.folder = folder
        self.slot_index = slot_index
        self.port = port
        self._active = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active >= MAX_CONNECTIONS:
            writer.close()
            return
        self._active += 1
        try:
            try:
                up_reader, up_writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(socket_path(self.folder, self.slot_index))),
                    CONNECT_SECONDS,
                )
            except (OSError, asyncio.TimeoutError):
                return  # the cache is off, or the web app is restarting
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
                logger.warning("Can't find this container's address. Set ACT_CI_CACHE_PROXY_ADDRESS.")
            else:
                try:
                    await asyncio.to_thread(
                        write_address, self.folder, self.slot_index, f"{address}:{self.port}"
                    )
                except OSError as exc:
                    logger.warning("Can't write the cache address: %s", exc)
            await asyncio.sleep(ADDRESS_REFRESH_SECONDS)

    async def serve(self, configured: str | None) -> None:
        server = await asyncio.start_server(self.handle, host="0.0.0.0", port=self.port)
        logger.info("Forwarding cache requests on port %s for slot %s", self.port, self.slot_index)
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
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
    )
    folder = Path(os.environ.get("ACT_CI_CACHE_DIR", "").strip() or DEFAULT_DIR)
    slot_index = int(os.environ.get("ACT_CI_CACHE_SLOT", "").strip() or 0)
    port = int(os.environ.get("ACT_CI_CACHE_PROXY_PORT", "").strip() or DEFAULT_PORT)
    raw = os.environ.get("ACT_CI_CACHE_PROXY_ADDRESS", "").strip()
    configured = None
    if raw:
        if parse_address(f"{raw}:{port}") is None:
            raise SystemExit("ACT_CI_CACHE_PROXY_ADDRESS must be an IPv4 address jobs can reach.")
        configured = raw
    if slot_index < 0 or not 0 < port < 65536:
        raise SystemExit("ACT_CI_CACHE_SLOT or ACT_CI_CACHE_PROXY_PORT isn't valid.")
    asyncio.run(CacheProxy(folder, slot_index, port).serve(configured))


if __name__ == "__main__":
    main()
