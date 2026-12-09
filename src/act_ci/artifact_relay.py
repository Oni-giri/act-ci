"""Lets jobs reach act's artifact server without putting the web app on their network (ACT-36).

act starts its artifact server inside the web app's container, but jobs run on a separate
network (ACT-23). So, as for the dependency cache:

- act's artifact server listens on ``127.0.0.1`` in the web app's container, on a port fixed per
  slot (``artifact_server_port``).
- This relay listens on ``slot-<n>-artifacts.sock`` in the folder shared with the proxies
  (``ACT_CI_CACHE_DIR``), and passes each connection on to that port, and nowhere else.
- The slot's artifact proxy (``act-ci-artifact-proxy``, see cache_proxy.py) sits on the slot's
  jobs network, passes bytes between jobs and that socket, and writes the address jobs use.
- Act-CI gives act that address as ``ACTIONS_RUNTIME_URL``, and the run's job firewall lets
  jobs reach it on its one TCP port.

act checks each request itself: everything but v4 upload and download URLs needs the run's
``ACTIONS_RUNTIME_TOKEN``, and those URLs are signed. Between runs nothing listens on the
port, so connections are just closed.

act's artifact server has no size limit, and it writes into the data folder. So the relay counts
the bytes jobs send during a run (``limit_uploads``): past the run's allowance it closes every
connection and refuses new ones until the next run.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path
from typing import Callable

from act_ci.cache_proxy import PIECE_BYTES, _pipe

logger = logging.getLogger("act_ci.artifact_relay")

ARTIFACT_PORT_BASE = 34567  # act's default --artifact-server-port
MAX_CONNECTIONS = 64
CONNECT_SECONDS = 5.0


def artifact_server_port(slot_index: int) -> int:
    """The port act's artifact server uses for a slot's runs."""
    return ARTIFACT_PORT_BASE + slot_index


class ArtifactRelay:
    def __init__(self, socket_path: Path, target_port: int, target_host: str = "127.0.0.1") -> None:
        self.socket_path = socket_path
        self.target_host = target_host
        self.target_port = target_port
        self._server: asyncio.AbstractServer | None = None
        self._active = 0
        # Per run: how many bytes jobs may still send, and what to do when they send more.
        self._limit: int | None = None
        self._sent = 0
        self._blocked = False
        self._on_exceeded: Callable[[], None] | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    def limit_uploads(
        self, limit_bytes: int | None, on_exceeded: Callable[[], None] | None = None
    ) -> None:
        """Start a run: jobs may send at most ``limit_bytes`` in all (None: no limit).
        ``on_exceeded`` is called once if they send more."""
        self._limit = limit_bytes
        self._sent = 0
        self._blocked = False
        self._on_exceeded = on_exceeded

    @property
    def sent_bytes(self) -> int:
        return self._sent

    @property
    def blocked(self) -> bool:
        return self._blocked

    def block(self) -> None:
        """Close every connection and refuse new ones until the next ``limit_uploads``."""
        self._blocked = True
        for writer in list(self._writers):
            writer.close()

    def _exceeded(self) -> None:
        if self._blocked:
            return
        callback, self._on_exceeded = self._on_exceeded, None
        self.block()
        if callback is not None:
            try:
                callback()
            except Exception:  # noqa: BLE001 - a note that can't be written mustn't break the relay
                logger.exception("Could not note the artifact upload limit")

    async def _pipe_counted(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Pass bytes from a job to act, counting them against the run's allowance."""
        try:
            while data := await reader.read(PIECE_BYTES):
                if self._blocked:
                    return
                if self._limit is not None:
                    self._sent += len(data)
                    if self._sent > self._limit:
                        self._exceeded()
                        return
                writer.write(data)
                await writer.drain()
            if writer.can_write_eof():
                writer.write_eof()
        except (OSError, RuntimeError):
            pass

    async def start(self) -> None:
        """Listen on the socket. Raises OSError if it can't."""
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.socket_path.unlink(missing_ok=True)  # left by an earlier start
        self._server = await asyncio.start_unix_server(self.handle, path=str(self.socket_path))
        # Only the artifact proxy, which shares this folder, connects here.
        os.chmod(self.socket_path, 0o660)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        with contextlib.suppress(OSError):
            self.socket_path.unlink()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active >= MAX_CONNECTIONS or self._blocked:
            writer.close()
            return
        self._active += 1
        self._writers.add(writer)
        try:
            try:
                up_reader, up_writer = await asyncio.wait_for(
                    asyncio.open_connection(self.target_host, self.target_port),
                    CONNECT_SECONDS,
                )
            except (OSError, asyncio.TimeoutError):
                return  # no run with an artifact server on this slot right now
            self._writers.add(up_writer)
            to_act = asyncio.create_task(self._pipe_counted(reader, up_writer))
            try:
                await _pipe(up_reader, writer)
            finally:
                to_act.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await to_act
                up_writer.close()
                self._writers.discard(up_writer)
        finally:
            self._active -= 1
            self._writers.discard(writer)
            writer.close()
