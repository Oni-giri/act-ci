"""Reads large logs and builds their responses without blocking the event loop."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Iterable, Iterator, TypeVar

from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

T = TypeVar("T")

# One response can hold many copies of a run's logs, so limit how many are built at once.
MAX_CONCURRENT_LOG_READS = 2

# Escaping or encoding one long string holds Python's interpreter lock until it finishes, which
# blocks the event loop even from a worker thread. Working in pieces lets other threads run.
TEXT_PIECE_CHARS = 64 * 1024

# How long a busy thread can keep the interpreter lock when another thread wants it. SQLite calls
# give up the lock and have to get it back, so the waits add up. Next to a busy thread, a log write
# that normally takes 9 ms took 146 ms with Python's default of 5 ms, and 22 ms with this.
THREAD_SWITCH_SECONDS = 0.0005


class LogReadPool:
    """Runs a few log reads at a time. Waiting reads don't use a worker thread.

    ``func`` must also build the response body, because encoding a large log blocks the event
    loop too. Authenticate first, so rejected requests can't take a place.
    """

    def __init__(self, limit: int = MAX_CONCURRENT_LOG_READS) -> None:
        self._places = asyncio.Semaphore(limit)

    async def run(self, func: Callable[..., T], *args: Any) -> T:
        async with self._places:
            return await run_in_threadpool(func, *args)


def text_pieces(text: str) -> Iterator[str]:
    """Split text that will be escaped one character at a time, as in HTML and JSON.

    Mask secrets first: masking needs the full text.
    """
    for start in range(0, len(text), TEXT_PIECE_CHARS):
        yield text[start : start + TEXT_PIECE_CHARS]


def encode_pieces(pieces: Iterable[str]) -> bytes:
    return b"".join([piece.encode("utf-8") for piece in pieces])


def iter_json(
    value: Any, *, indent: int = 0, ensure_ascii: bool = False, _level: int = 0
) -> Iterator[str]:
    """Yield the same JSON as ``json.dumps()``, in small pieces. Dict keys must be strings.

    Without ``indent``, the output is compact, like ``JSONResponse``.
    """
    if isinstance(value, str):
        yield '"'
        for piece in text_pieces(value):
            yield json.dumps(piece, ensure_ascii=ensure_ascii)[1:-1]
        yield '"'
    elif isinstance(value, (dict, list, tuple)) and value:
        is_dict = isinstance(value, dict)
        newline = "\n" + " " * (indent * (_level + 1)) if indent else ""
        prefix = ("{" if is_dict else "[") + newline
        for item in value:
            yield prefix
            if is_dict:
                if not isinstance(item, str):
                    raise TypeError(f"JSON keys must be strings, not {type(item).__name__}")
                yield json.dumps(item, ensure_ascii=ensure_ascii) + (": " if indent else ":")
            yield from iter_json(
                value[item] if is_dict else item,
                indent=indent,
                ensure_ascii=ensure_ascii,
                _level=_level + 1,
            )
            prefix = "," + newline
        yield ("\n" + " " * (indent * _level) if indent else "") + ("}" if is_dict else "]")
    else:
        yield json.dumps(value, ensure_ascii=ensure_ascii, allow_nan=False)


def encode_json(value: Any) -> bytes:
    """Encode like ``JSONResponse``, without holding the interpreter lock for long."""
    return encode_pieces(iter_json(value))


def json_response(value: Any) -> Response:
    return Response(content=encode_json(value), media_type="application/json")
