"""The HTTP server that ``actions/cache`` uses during a run.

Each slot has one server. It listens either on a unix socket, which a small cache proxy on the
slot's jobs network forwards to (see cache_proxy.py), or on a TCP address that jobs can reach.
It only serves the cache API: it can't reach the admin pages or anything else in Act-CI.

Each run gets a random token, which must start every request's path. The token picks the run, so
a run only sees its own repository's entries. Job code can send anything, so the size of every
request, the number of connections and how long they can be idle are all limited. A connection
that hasn't sent a valid token yet has a short total deadline and its own small limit, so it
can't use up the connections a run needs. A problem here only affects that run's cache, never
its result.

This supports version 1 of the GitHub Actions cache API, as act's built-in cache server does.
That server has no limits, stops the run if it can't start, and can't combine runs' entries.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

from act_ci.dep_cache import CacheError, RunCache

logger = logging.getLogger("act_ci.cache_server")

API_PATH = "/_apis/artifactcache"
MAX_CONNECTIONS = 32  # for each run, once its token is checked
MAX_WAITING = 16  # connections that haven't sent a valid token yet
WAITING_SECONDS = 10.0  # total time to send a valid token
IDLE_SECONDS = 60
MAX_JSON_BYTES = 64 * 1024
MAX_KEYS = 10  # GitHub's limit
PIECE_BYTES = 256 * 1024
STOP_SECONDS = 5.0

_CONTENT_RANGE_RE = re.compile(r"bytes (\d{1,15})-(\d{1,15})/\*")
_RANGE_RE = re.compile(r"bytes=(\d{1,15})-(\d{0,15})")
_CHUNK_RE = re.compile(rb"([0-9a-fA-F]{1,8})[ \t]*(?:;[^\r\n]*)?\r?\n")


@dataclass(eq=False)
class _Registered:
    run: RunCache
    url: str  # what jobs use, ending in "/<token>/"
    connections: set[socket.socket] = field(default_factory=set)
    removed: bool = False


class CacheServer:
    """One slot's cache server. Runs are added while they're active and removed when they end."""

    def __init__(self, *, address: str | None = None, socket_path: Path | None = None) -> None:
        """Listen on ``address`` (any free port) or ``socket_path``. Raises OSError if it can't."""
        if (address is None) == (socket_path is None):
            raise ValueError("Give either an address or a socket path")
        self.socket_path = socket_path
        self._http = _HttpServer(address, socket_path)
        self._thread = threading.Thread(
            target=self._http.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="act-ci-cache",
            daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int | None:
        if self.socket_path is not None:
            return None
        return int(self._http.server_address[1])

    def add_run(self, run: RunCache, base_url: str) -> str:
        """Start serving a run. ``base_url`` is how jobs reach this server. Returns the run's URL."""
        url = f"{base_url.rstrip('/')}/{run.token}/"
        self._http.add(_Registered(run, url))
        return url

    def remove_run(self, run: RunCache) -> bool:
        """Stop serving a run and end its requests. Returns False if any are still active."""
        return self._http.remove(run, STOP_SECONDS)

    def close(self) -> bool:
        """Stop listening and end every request. Returns False if any are still active."""
        self._http.shutdown()
        self._http.server_close()
        ended = self._http.close_connections(STOP_SECONDS)
        if self.socket_path is not None:
            self.socket_path.unlink(missing_ok=True)
        return ended


class _HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = MAX_WAITING

    def __init__(self, address: str | None, socket_path: Path | None) -> None:
        self._runs: list[_Registered] = []
        self._waiting: dict[socket.socket, float] = {}  # connection -> deadline
        self._bound: dict[socket.socket, _Registered] = {}
        self._changed = threading.Condition()
        self._stopping = False
        if socket_path is not None:
            self.address_family = socket.AF_UNIX
            socket_path.unlink(missing_ok=True)  # left by an earlier start
            super().__init__(str(socket_path), _Handler)  # type: ignore[arg-type]
        else:
            super().__init__((address or "", 0), _Handler)

    def server_bind(self) -> None:
        # HTTPServer would also look up the host name, which can be slow.
        self.socket.bind(self.server_address)
        if self.address_family == socket.AF_UNIX:
            # Only the cache proxy, which shares this folder, connects here.
            os.chmod(self.server_address, 0o660)  # type: ignore[arg-type]
        self.server_address = self.socket.getsockname()

    # ---- Runs ----

    def add(self, registered: _Registered) -> None:
        with self._changed:
            self._runs.append(registered)

    def remove(self, run: RunCache, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._changed:
            found = [r for r in self._runs if r.run is run]
            self._runs = [r for r in self._runs if r.run is not run]
            for registered in found:
                registered.removed = True
                for connection in registered.connections:
                    _shut(connection)
            return self._wait(lambda: any(r.connections for r in found), deadline)

    def authenticate(self, connection: socket.socket, token: str) -> _Registered:
        """Find the run for this token, and count the connection towards that run's limit."""
        given = token.encode("utf-8", "replace")
        with self._changed:
            bound = self._bound.get(connection)
            found = None
            for registered in self._runs:
                if hmac.compare_digest(given, registered.run.token.encode()):
                    found = registered
            if bound is not None:
                # A connection can only be used for one run.
                if found is not bound or bound.removed:
                    raise CacheError(404, "Not found")
                return bound
            if found is None:
                raise CacheError(404, "Not found")
            if len(found.connections) >= MAX_CONNECTIONS:
                raise CacheError(503, "This run has too many cache connections")
            self._waiting.pop(connection, None)
            found.connections.add(connection)
            self._bound[connection] = found
            return found

    # ---- Connections ----

    def verify_request(self, request: Any, client_address: Any) -> bool:
        with self._changed:
            if self._stopping or len(self._waiting) >= MAX_WAITING:
                return False
            self._waiting[request] = time.monotonic() + WAITING_SECONDS
            return True

    def service_actions(self) -> None:
        """End connections that haven't sent a valid token in time. Runs between requests."""
        now = time.monotonic()
        with self._changed:
            for connection, deadline in self._waiting.items():
                if deadline <= now:
                    _shut(connection)

    def process_request(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request(request, client_address)
        except BaseException:  # the thread didn't start, so it can't do this itself
            self._forget(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._forget(request)

    def _forget(self, request: Any) -> None:
        with self._changed:
            self._waiting.pop(request, None)
            registered = self._bound.pop(request, None)
            if registered is not None:
                registered.connections.discard(request)
            self._changed.notify_all()

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.debug("Cache connection ended early", exc_info=True)

    def close_connections(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._changed:
            self._stopping = True
            for connection in [*self._waiting, *self._bound]:
                _shut(connection)
            return self._wait(lambda: bool(self._waiting or self._bound), deadline)

    def _wait(self, busy: Any, deadline: float) -> bool:
        """Wait, holding the lock, until ``busy()`` is False. Returns False on timeout."""
        while busy():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._changed.wait(remaining)
        return True


def _shut(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "act-ci-cache"
    sys_version = ""
    timeout = IDLE_SECONDS
    server: _HttpServer
    registered: _Registered | None = None

    def log_message(self, format: str, *args: Any) -> None:
        pass  # the URL contains the token

    def do_GET(self) -> None:
        self._respond()

    do_HEAD = do_POST = do_PATCH = do_GET

    def _respond(self) -> None:
        self._body_read = False
        self._started = False
        try:
            self._route()
        except CacheError as exc:
            self._json(exc.status, {"message": str(exc)})
        except (OSError, sqlite3.Error) as exc:
            if self._started or isinstance(exc, (ConnectionError, TimeoutError)):
                raise
            run_id = self.registered.run.run_id if self.registered else "a run"
            logger.warning("Cache request failed for %s: %s", run_id, exc)
            self._json(503, {"message": "The cache isn't available"})

    @property
    def run(self) -> RunCache:
        assert self.registered is not None
        return self.registered.run

    def _route(self) -> None:
        url = urlsplit(self.path)
        token, slash, rest = url.path.removeprefix("/").partition("/")
        self.registered = None  # until this request's token is checked
        self.registered = self.server.authenticate(self.connection, token)
        path = slash + rest
        if not path.startswith(API_PATH + "/"):
            raise CacheError(404, "Not found")
        parts = path.removeprefix(API_PATH + "/").split("/")
        match (self.command, parts):
            case ("GET", ["cache"]):
                self._find(parse_qs(url.query, max_num_fields=10))
            case ("POST", ["caches"]):
                self._reserve()
            case ("PATCH", ["caches", upload]):
                self._upload(_number(upload))
            case ("POST", ["caches", upload]):
                self._commit(_number(upload))
            case ("GET" | "HEAD", ["artifacts", entry]):
                self._download(entry)
            case ("POST", ["clean"]):
                self._read_json()
                self._json(200, {})
            case _:
                raise CacheError(404, "Not found")

    def _find(self, query: dict[str, list[str]]) -> None:
        self._body_read = not self._has_body()
        keys = query.get("keys", [""])[0].split(",")[:MAX_KEYS]
        hit = self.run.find(keys, query.get("version", [""])[0])
        if hit is None:
            self._json(204, None)
            return
        location = f"{self._base_url()}{API_PATH}/artifacts/{hit.entry}"
        self._json(200, {"result": "hit", "archiveLocation": location, "cacheKey": hit.key})

    def _reserve(self) -> None:
        body = self._read_json()
        key, version, size = body.get("key"), body.get("version"), body.get("cacheSize")
        if not isinstance(key, str) or not isinstance(version, str):
            raise CacheError(400, "The cache key and version must be text")
        if not _is_int(size) or size <= 0:
            size = None  # old actions don't send a size
        self._json(200, {"cacheId": self.run.reserve(key, version, size)})

    def _upload(self, upload_id: int) -> None:
        match = _CONTENT_RANGE_RE.fullmatch(self.headers.get("Content-Range", ""))
        if match is None:
            raise CacheError(400, "Invalid Content-Range")
        start, end = int(match.group(1)), int(match.group(2)) + 1
        with self.run.start_write(upload_id, start, end) as writer:
            for piece in self._body():
                writer.write(piece)
            if writer.position != end:
                raise CacheError(400, "Less data was sent than the Content-Range says")
        self._json(200, {})

    def _commit(self, upload_id: int) -> None:
        size = self._read_json().get("size")
        if not _is_int(size):
            raise CacheError(400, "The cache size must be a number")
        self.run.commit(upload_id, size)
        self._json(200, {})

    def _download(self, entry: str) -> None:
        self._body_read = not self._has_body()
        fd = self.run.open_entry(entry)
        if fd is None:
            raise CacheError(404, "Not found")
        with os.fdopen(fd, "rb") as file:
            size = os.fstat(file.fileno()).st_size
            start, end, status = 0, size, 200
            match = _RANGE_RE.fullmatch(self.headers.get("Range", ""))
            if match is not None:
                start = int(match.group(1))
                end = min(size, int(match.group(2)) + 1) if match.group(2) else size
                if start >= end:
                    raise CacheError(416, "That range isn't in the file")
                status = 206
            self._start(status, end - start, "application/octet-stream")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end - 1}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if self.command == "GET":
                self.connection.sendfile(file, start, end - start)

    # ---- Reading requests and sending responses ----

    def _base_url(self) -> str:
        assert self.registered is not None
        return self.registered.url.rstrip("/")

    def _has_body(self) -> bool:
        return (
            "Transfer-Encoding" in self.headers or self.headers.get("Content-Length", "0") != "0"
        )

    def _read_json(self) -> dict[str, Any]:
        data = bytearray()
        for piece in self._body():
            data += piece
            if len(data) > MAX_JSON_BYTES:
                raise CacheError(413, "The request is too large")
        try:
            body = json.loads(data or b"{}")
        except (ValueError, RecursionError) as exc:
            raise CacheError(400, "Invalid JSON") from exc
        if not isinstance(body, dict):
            raise CacheError(400, "Invalid JSON")
        return body

    def _body(self) -> Iterator[bytes]:
        encodings = self.headers.get_all("Transfer-Encoding", [])
        lengths = self.headers.get_all("Content-Length", [])
        if encodings:
            if lengths or [e.strip().lower() for e in encodings] != ["chunked"]:
                raise CacheError(400, "Invalid Transfer-Encoding")
            while size := self._chunk_size():
                yield from self._exactly(size)
                if self.rfile.readline(3) not in (b"\r\n", b"\n"):
                    raise CacheError(400, "Invalid chunk")
            for _ in range(20):  # optional headers after the last chunk
                if self.rfile.readline(1024) in (b"\r\n", b"\n"):
                    break
            else:
                raise CacheError(400, "Invalid chunk")
        else:
            length = lengths[0] if lengths else "0"
            if len(lengths) > 1 or not re.fullmatch(r"[0-9]{1,15}", length):
                raise CacheError(400, "Invalid Content-Length")
            yield from self._exactly(int(length))
        self._body_read = True

    def _chunk_size(self) -> int:
        match = _CHUNK_RE.fullmatch(self.rfile.readline(1024))
        if match is None:
            raise CacheError(400, "Invalid chunk")
        return int(match.group(1), 16)

    def _exactly(self, size: int) -> Iterator[bytes]:
        while size:
            piece = self.rfile.read1(min(size, PIECE_BYTES))
            if not piece:
                raise ConnectionError("The request ended early")
            size -= len(piece)
            yield piece

    def _start(self, status: int, length: int, content_type: str) -> None:
        self._started = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if status != 204:
            self.send_header("Content-Length", str(length))
        if not self._body_read or self.registered is None:
            # Don't treat the rest of this request as the start of the next one, and don't let
            # a connection without a valid token keep trying. This header also makes the server
            # close the connection.
            self.send_header("Connection", "close")

    def _json(self, status: int, body: dict[str, Any] | None) -> None:
        data = b"" if body is None else json.dumps(body).encode()
        self._start(status, len(data), "application/json")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _number(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", text):
        raise CacheError(404, "Not found")
    return int(text)
