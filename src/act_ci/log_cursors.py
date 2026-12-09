"""Signed cursors for live log updates (ACT-43): send only the text a browser hasn't got.

Masking needs a step's full text: a secret can be split across two writes, and a secret added to
the repository later must hide text written before. So every update masks the whole stored log
again, and cuts the new piece from that. The cursor says how much of the masked text the browser
has, with a keyed hash of it. If the masked text no longer starts with what the browser has (the
log was cleared, or masking changed earlier text), the update starts again from the beginning
(``reset``). So the browser's text is always a prefix of a full masked read, and all of it once
``complete``.

The browser keeps cursors and sends them back unchanged. They're signed with a key derived from
the master key, and bound to one run's step. Nothing in them is derived from secrets without
that key: the masker's fingerprint is an unsalted hash of the secret values, so a cursor only
holds an HMAC of it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import struct
from dataclasses import dataclass
from typing import Any

from act_ci.log_reads import TEXT_PIECE_CHARS

CURSOR_VERSION = 1
TAG_BYTES = 16
# version, offset, log_chars, flags, hash of the masked text sent so far, keyed masker fingerprint
_PAYLOAD = struct.Struct(f">BIIB{TAG_BYTES}s{TAG_BYTES}s")
_CURSOR_BYTES = _PAYLOAD.size + TAG_BYTES
CURSOR_CHARS = len(base64.urlsafe_b64encode(b"\0" * _CURSOR_BYTES).rstrip(b"="))
_CLEARED = 1
_COMPLETE = 2
_MAX_UINT32 = 2**32 - 1


@dataclass(frozen=True)
class LogCursor:
    offset: int  # characters of masked text the browser has
    prefix_tag: bytes  # keyed hash of those characters
    log_chars: int  # stored (unmasked) log length when the cursor was made
    cleared: bool  # the log had been cleared by log retention
    complete: bool  # the browser had all of the masked text
    masker_tag: bytes  # keyed hash of the masker's fingerprint


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")


def _bound(*values: str) -> bytes:
    out = bytearray()
    for value in values:
        raw = _utf8(value)
        out += len(raw).to_bytes(4, "big") + raw
    return bytes(out)


class LogCursorSigner:
    """Makes and checks cursors with one key (``SecretBox.derive_log_cursor_key()``)."""

    def __init__(self, key: bytes) -> None:
        if len(key) < 16:
            raise ValueError("Log cursor key must be at least 16 bytes")
        self._key = key

    def masker_tag(self, fingerprint: str) -> bytes:
        return hmac.new(self._key, b"masker\0" + _utf8(fingerprint), hashlib.sha256).digest()[
            :TAG_BYTES
        ]

    def prefix_hasher(self) -> Any:
        """An HMAC to feed masked text into, in order (``hash_text``)."""
        return hmac.new(self._key, b"prefix\0", hashlib.sha256)

    def _signature(self, payload: bytes, run_id: str, job_id: str, step_id: str) -> bytes:
        message = b"cursor\0" + payload + _bound(run_id, job_id, step_id)
        return hmac.new(self._key, message, hashlib.sha256).digest()[:TAG_BYTES]

    def sign(self, cursor: LogCursor, *, run_id: str, job_id: str, step_id: str) -> str:
        payload = _PAYLOAD.pack(
            CURSOR_VERSION,
            cursor.offset,
            cursor.log_chars,
            (_CLEARED if cursor.cleared else 0) | (_COMPLETE if cursor.complete else 0),
            cursor.prefix_tag,
            cursor.masker_tag,
        )
        token = payload + self._signature(payload, run_id, job_id, step_id)
        return base64.urlsafe_b64encode(token).rstrip(b"=").decode("ascii")

    def verify(
        self, token: str | None, *, run_id: str, job_id: str, step_id: str
    ) -> LogCursor | None:
        """The cursor, or ``None`` if it's missing, malformed, tampered with, or another step's."""
        if not token or len(token) != CURSOR_CHARS or not token.isascii():
            return None
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        except (binascii.Error, ValueError):
            return None
        if len(raw) != _CURSOR_BYTES:
            return None
        payload, signature = raw[: _PAYLOAD.size], raw[_PAYLOAD.size :]
        if not hmac.compare_digest(signature, self._signature(payload, run_id, job_id, step_id)):
            return None
        version, offset, log_chars, flags, prefix_tag, masker_tag = _PAYLOAD.unpack(payload)
        if version != CURSOR_VERSION or flags & ~(_CLEARED | _COMPLETE):
            return None
        return LogCursor(
            offset=offset,
            prefix_tag=prefix_tag,
            log_chars=log_chars,
            cleared=bool(flags & _CLEARED),
            complete=bool(flags & _COMPLETE),
            masker_tag=masker_tag,
        )


def hash_text(hasher: Any, text: str) -> None:
    """Add text to a hash in pieces, so a long log doesn't hold the interpreter lock for long."""
    for start in range(0, len(text), TEXT_PIECE_CHARS):
        hasher.update(_utf8(text[start : start + TEXT_PIECE_CHARS]))


def cut_piece(text: str, start: int, budget_bytes: int) -> str:
    """The longest piece of ``text`` from ``start`` whose UTF-8 fits in ``budget_bytes``, and at
    least one character if any is left, so a step always moves on. Never splits a character."""
    if start >= len(text):
        return ""
    candidate = text[start : start + max(budget_bytes, 1)]  # each character is 1 byte or more
    encoded = _utf8(candidate)
    if len(encoded) <= budget_bytes:
        return candidate
    piece = encoded[: max(budget_bytes, 0)].decode("utf-8", "ignore")  # drops a cut character
    return piece or candidate[:1]


@dataclass(frozen=True)
class StepUpdate:
    text: str  # append to the browser's text, or replace it when ``reset``
    reset: bool
    cursor: str
    complete: bool
    log_chars: int


def step_update(
    signer: LogCursorSigner,
    *,
    run_id: str,
    job_id: str,
    step_id: str,
    masked: str,
    log_chars: int,
    cleared: bool,
    masker_tag: bytes,
    cursor: LogCursor | None,
    budget_bytes: int,
) -> StepUpdate:
    """The next piece of a step's masked text for a browser that has what ``cursor`` says.

    ``masked`` must be the step's whole stored log, masked, as read with ``log_chars``.
    """
    hasher = signer.prefix_hasher()
    start = 0
    if cursor is not None and cursor.offset <= len(masked):
        sent = hasher.copy()
        hash_text(sent, masked[: cursor.offset])
        if hmac.compare_digest(sent.digest()[:TAG_BYTES], cursor.prefix_tag):
            start = cursor.offset
            hasher = sent
    piece = cut_piece(masked, start, budget_bytes)
    hash_text(hasher, piece)
    end = start + len(piece)
    if end > _MAX_UINT32 or log_chars > _MAX_UINT32:
        raise ValueError("Log too long for a cursor")
    new_cursor = LogCursor(
        offset=end,
        prefix_tag=hasher.digest()[:TAG_BYTES],
        log_chars=log_chars,
        cleared=cleared,
        complete=end == len(masked),
        masker_tag=masker_tag,
    )
    return StepUpdate(
        text=piece,
        reset=start == 0,
        cursor=signer.sign(new_cursor, run_id=run_id, job_id=job_id, step_id=step_id),
        complete=new_cursor.complete,
        log_chars=log_chars,
    )


def full_cursor(
    signer: LogCursorSigner,
    *,
    run_id: str,
    job_id: str,
    step_id: str,
    masked: str,
    log_chars: int,
    cleared: bool,
    masker_tag: bytes,
) -> str:
    """A complete cursor for a browser that already shows all of ``masked`` (the run page)."""
    hasher = signer.prefix_hasher()
    hash_text(hasher, masked)
    cursor = LogCursor(
        offset=len(masked),
        prefix_tag=hasher.digest()[:TAG_BYTES],
        log_chars=log_chars,
        cleared=cleared,
        complete=True,
        masker_tag=masker_tag,
    )
    return signer.sign(cursor, run_id=run_id, job_id=job_id, step_id=step_id)


def can_skip(
    cursor: LogCursor | None, *, log_chars: int, cleared: bool, masker_tag: bytes
) -> bool:
    """Whether a browser with ``cursor`` already has all of the step's masked text, without
    reading or masking it: only a complete cursor for the same stored text and masker."""
    return (
        cursor is not None
        and cursor.complete
        and cursor.log_chars == log_chars
        and cursor.cleared == cleared
        and hmac.compare_digest(cursor.masker_tag, masker_tag)
    )
