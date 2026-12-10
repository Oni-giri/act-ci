"""Encryption at rest, token hashing, CSRF tokens, and secret masking."""

from __future__ import annotations

import base64
import hashlib
import heapq
import hmac
import json
import os
import re
import secrets
import time
import urllib.parse
from pathlib import Path
from typing import Iterable, Iterator

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def _derive_fernet_key(raw_material: bytes, context: bytes = b"act-ci-fernet-v1") -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"act-ci-static-salt-v1",
        info=context,
    )
    return base64.urlsafe_b64encode(hkdf.derive(raw_material))


class SecretBox:
    """Encrypts and decrypts credentials, workflow secrets, and overlays at rest."""

    def __init__(self, master_secret: str) -> None:
        if not master_secret or len(master_secret.strip()) < 16:
            raise ValueError("Master secret must be at least 16 characters")
        self._raw = master_secret.encode("utf-8")
        self._fernet = Fernet(_derive_fernet_key(self._raw))

    @classmethod
    def from_data_dir(cls, data_dir: Path, env_key: str | None = None) -> "SecretBox":
        if env_key and len(env_key.strip()) >= 16:
            return cls(env_key.strip())
        data_dir.mkdir(parents=True, exist_ok=True)
        key_file = data_dir / "master.key"
        if key_file.exists():
            stored = key_file.read_text(encoding="utf-8").strip()
            return cls(stored)
        generated = secrets.token_hex(32)
        fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (generated + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return cls(generated)

    def encrypt_str(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt_str(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")

    def encrypt_dict(self, data: dict[str, str]) -> str:
        if not data:
            return ""
        payload = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return self.encrypt_str(payload)

    def decrypt_dict(self, ciphertext: str) -> dict[str, str]:
        if not ciphertext:
            return {}
        raw = self.decrypt_str(ciphertext)
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return {}
        return {str(k): str(v) for k, v in parsed.items()}

    def derive_csrf_secret(self, explicit_csrf: str | None = None) -> bytes:
        if explicit_csrf and len(explicit_csrf.strip()) >= 16:
            return explicit_csrf.strip().encode("utf-8")
        return hmac.new(self._raw, b"act-ci-csrf-v1", hashlib.sha256).digest()

    def derive_admin_session_secret(self) -> bytes:
        return hmac.new(
            self._raw, b"act-ci-admin-session-v1", hashlib.sha256
        ).digest()

    def derive_run_reuse_secret(self) -> bytes:
        """Key for the hashes that decide whether a passing result can be reused."""
        return hmac.new(self._raw, b"act-ci-run-reuse-v1", hashlib.sha256).digest()

    def derive_backup_mac_key(self) -> bytes:
        """The key that signs backups (ACT-40), separate from every other use of the master key."""
        return hmac.new(self._raw, b"act-ci-backup-mac-v1", hashlib.sha256).digest()

    def derive_log_cursor_key(self) -> bytes:
        """The key that signs live log cursors (ACT-43), separate from every other use."""
        return hmac.new(self._raw, b"act-ci-log-cursor-v1", hashlib.sha256).digest()

    def key_fingerprint(self) -> str:
        """A one-way ID of the master key, so a restore can check it has the right key."""
        return hmac.new(self._raw, b"act-ci-key-fingerprint-v1", hashlib.sha256).hexdigest()


def generate_api_token() -> tuple[str, str, str]:
    """Return (raw_token, token_hash, token_prefix). Raw token is shown only once."""
    body = secrets.token_urlsafe(32)
    raw_token = f"actci_{body}"
    token_hash = hash_api_token(raw_token)
    token_prefix = raw_token[:12]
    return raw_token, token_hash, token_prefix


def hash_api_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


CSRF_COOKIE_NAME = "act_ci_csrf_sid"
CSRF_DEFAULT_TTL_SECONDS = 12 * 3600
# A CSRF session ID: 16 random bytes as lowercase hex (CsrfSigner.generate_session_id).
_SESSION_ID = re.compile(r"[0-9a-f]{32}")


class CsrfSigner:
    """Session-bound, TTL-enforced HMAC CSRF token signer."""

    def __init__(
        self, secret: bytes, ttl_seconds: int = CSRF_DEFAULT_TTL_SECONDS
    ) -> None:
        self._secret = secret
        self.ttl_seconds = ttl_seconds

    @staticmethod
    def generate_session_id() -> str:
        return secrets.token_hex(16)

    @staticmethod
    def is_valid_session_id(session_id: str | None) -> bool:
        # Exactly what generate_session_id makes: int(x, 16) would also take "0x…", "-…", "_".
        return session_id is not None and _SESSION_ID.fullmatch(session_id) is not None

    def issue(self, session_id: str = "", *, now: int | None = None) -> str:
        nonce = secrets.token_hex(16)
        ts = int(time.time()) if now is None else int(now)
        ts_hex = f"{ts:x}"
        payload = f"{session_id}:{nonce}:{ts_hex}"
        sig = hmac.new(
            self._secret, payload.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return f"{nonce}.{ts_hex}.{sig}"

    def verify(
        self,
        token: str | None,
        session_id: str = "",
        *,
        now: int | None = None,
    ) -> bool:
        if not token:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        nonce, ts_hex, sig = parts
        if len(nonce) != 32 or len(sig) != 64 or not (1 <= len(ts_hex) <= 16):
            return False
        try:
            issued_at = int(ts_hex, 16)
            int(nonce, 16)
        except ValueError:
            return False

        current_ts = int(time.time()) if now is None else int(now)
        # Allow small clock skew (60s) and enforce expiration TTL
        if issued_at > current_ts + 60:
            return False
        if current_ts - issued_at > self.ttl_seconds:
            return False

        payload = f"{session_id}:{nonce}:{ts_hex}"
        expected = hmac.new(
            self._secret, payload.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(sig, expected)


ADMIN_SESSION_COOKIE_NAME = "act_ci_admin_session"
ADMIN_SESSION_DEFAULT_TTL_SECONDS = 7 * 24 * 3600


class AdminSessionSigner:
    """Password verifier and HMAC-signed session cookie issuer for standalone Admin UI."""

    def __init__(
        self,
        secret: bytes,
        admin_password: str,
        ttl_seconds: int = ADMIN_SESSION_DEFAULT_TTL_SECONDS,
    ) -> None:
        if not admin_password or not admin_password.strip():
            raise ValueError("admin_password must be non-empty")
        self._secret = secret
        self.ttl_seconds = ttl_seconds
        self._pw_tag = hmac.new(
            secret, admin_password.strip().encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def check_password(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        cand_tag = hmac.new(
            self._secret, candidate.strip().encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(cand_tag, self._pw_tag)

    def issue(self, *, now: int | None = None) -> str:
        nonce = secrets.token_hex(16)
        ts = int(time.time()) if now is None else int(now)
        ts_hex = f"{ts:x}"
        payload = f"admin:{self._pw_tag[:16]}:{nonce}:{ts_hex}"
        sig = hmac.new(
            self._secret, payload.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return f"{nonce}.{ts_hex}.{sig}"

    def verify(self, token: str | None, *, now: int | None = None) -> bool:
        if not token:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        nonce, ts_hex, sig = parts
        if len(nonce) != 32 or len(sig) != 64 or not (1 <= len(ts_hex) <= 16):
            return False
        try:
            issued_at = int(ts_hex, 16)
            int(nonce, 16)
        except ValueError:
            return False

        current_ts = int(time.time()) if now is None else int(now)
        if issued_at > current_ts + 60:
            return False
        if current_ts - issued_at > self.ttl_seconds:
            return False

        payload = f"admin:{self._pw_tag[:16]}:{nonce}:{ts_hex}"
        expected = hmac.new(
            self._secret, payload.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(sig, expected)


class LoginRateLimiter:
    """In-memory sliding-window brute-force limiter for standalone Admin UI login."""

    def __init__(
        self, max_failures: int = 8, window_seconds: int = 300
    ) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, list[float]] = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        stale_keys = []
        for k, timestamps in self._failures.items():
            kept = [t for t in timestamps if t > cutoff]
            if kept:
                self._failures[k] = kept
            else:
                stale_keys.append(k)
        for k in stale_keys:
            self._failures.pop(k, None)

    def is_locked(self, key: str, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        self._prune(ts)
        return len(self._failures.get(key, ())) >= self.max_failures

    def record_failure(self, key: str, *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        self._prune(ts)
        self._failures.setdefault(key, []).append(ts)

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)


# How many characters one slice comparison checks when following a repeating run of text: big
# enough to be fast, small enough that the temporary copies stay small.
_RUN_BLOCK_CHARS = 1 << 16


def _smallest_period(needle: str) -> int:
    """The smallest ``p`` with ``needle[i] == needle[i + p]`` for every ``i``: ``len(needle)`` when
    two occurrences of the needle can't overlap (it has no border)."""
    # Knuth-Morris-Pratt failure function: the longest proper border is len(needle) - period.
    fail = [0] * len(needle)
    k = 0
    for i in range(1, len(needle)):
        ch = needle[i]
        while k and needle[k] != ch:
            k = fail[k - 1]
        if needle[k] == ch:
            k += 1
        fail[i] = k
    return len(needle) - (fail[-1] if needle else 0)


def _periodic_run_end(text: str, pos: int, period: int) -> int:
    """The first index from ``pos`` where ``text[i] != text[i - period]``, or ``len(text)``.

    Compares slices in blocks that double, then halves the block that differs, so a long run
    costs a few C-level comparisons instead of a Python step per character."""
    end = len(text)
    # Most runs end at once (a secret that starts and ends the same way, seen once): one
    # character comparison instead of a block search.
    if pos < end and text[pos] != text[pos - period]:
        return pos
    block = 64
    while pos < end:
        size = min(block, end - pos)
        if text[pos : pos + size] != text[pos - period : pos - period + size]:
            break
        pos += size
        block = min(block * 2, _RUN_BLOCK_CHARS)
    else:
        return end
    while size > 1:
        half = size // 2
        if text[pos : pos + half] == text[pos - period : pos - period + half]:
            pos += half
            size -= half
        else:
            size = half
    return pos


def _needle_spans(text: str, needle: str, period: int) -> Iterator[tuple[int, int]]:
    """Ranges covered by the needle's occurrences, in order. Overlapping occurrences that repeat
    every ``period`` characters come as one range, found with slice comparisons."""
    size = len(needle)
    start = text.find(needle)
    while start != -1:
        last = start
        if period < size:
            # Occurrences ``period`` apart overlap and repeat while the text keeps that period.
            # Every occurrence inside that run is one of them (the needle's first ``period``
            # characters can't equal a rotation of themselves, or its period would be smaller).
            run_end = _periodic_run_end(text, start + size, period)
            last = start + (run_end - start - size) // period * period
        yield start, last + size
        # The next occurrence is at least ``period`` after the last one: closer ones would
        # overlap it at a shift that isn't a period of the needle.
        start = text.find(needle, last + period)


def _mask_ranges(text: str, ranges: Iterable[tuple[int, int]]) -> str:
    """Replace each group of overlapping ranges (sorted by start) with ``***``. Ranges that only
    touch stay separate."""
    parts: list[str] = []
    pos = 0
    group_start = group_end = -1
    for start, end in ranges:
        if start < group_end:
            if end > group_end:
                group_end = end
            continue
        if group_end >= 0:
            parts.append(text[pos:group_start])
            parts.append("***")
            pos = group_end
        group_start, group_end = start, end
    if group_end >= 0:
        parts.append(text[pos:group_start])
        parts.append("***")
        pos = group_end
    parts.append(text[pos:])
    return "".join(parts)


class SecretMasker:
    """Masks sensitive credential and secret values in log lines and error messages."""

    def __init__(self, secrets_iter: Iterable[str]) -> None:
        candidates: set[str] = set()
        for item in secrets_iter:
            if not item:
                continue
            for variant in self._variants(item):
                if variant and len(variant) >= 3:
                    candidates.add(variant)
        # Longest first: the order masking tries them in (any order gives the same result).
        self._needles = sorted(candidates, key=len, reverse=True)
        # A needle with "*" could match across a "***" that replaced another one.
        self._has_star = any("*" in needle for needle in self._needles)
        self._periods: dict[str, int] = {}

    @staticmethod
    def _variants(val: str) -> list[str]:
        out = [val]
        stripped = val.strip()
        if stripped and stripped != val:
            out.append(stripped)
        # Multi-line secrets (like SSH deploy keys): mask every non-trivial line too
        for line in val.splitlines():
            s = line.strip()
            if len(s) >= 6 and not s.startswith("-----"):
                out.append(s)
        if len(stripped) >= 4:
            # "surrogatepass": a lone surrogate in a secret mustn't stop every log from loading.
            url_enc = urllib.parse.quote(stripped, safe="", errors="surrogatepass")
            if url_enc != stripped:
                out.append(url_enc)
            b64 = base64.b64encode(stripped.encode("utf-8", "surrogatepass")).decode("ascii")
            out.append(b64)
        return out

    def fingerprint(self) -> str:
        """Changes when the masked values change, without revealing them (for cache keys)."""
        digest = hashlib.sha256()
        for needle in self._needles:
            # "surrogatepass" keeps distinct needles distinct ("replace" made "\ud800" a "?").
            digest.update(
                len(needle).to_bytes(8, "big") + needle.encode("utf-8", "surrogatepass")
            )
        return digest.hexdigest()

    def _period(self, needle: str) -> int:
        period = self._periods.get(needle)
        if period is None:
            period = self._periods[needle] = _smallest_period(needle)
        return period

    def mask(self, text: str | None) -> str:
        """Replace every group of overlapping secret occurrences with ``***``.

        All occurrences are found in the original text and masked together, so overlapping
        secrets can't leave part of one visible ("abc123" and "123xyz" in "abc123xyz" give "***",
        ACT-53). Occurrences that only touch stay separate ("***" twice).
        """
        if not text:
            return ""
        # Counting costs the same as "in" when a needle is missing, and replacing needs the count.
        counts = {needle: text.count(needle) for needle in self._needles}
        present = [needle for needle in self._needles if counts[needle]]
        if not present:
            return text
        if not self._has_star:
            masked = self._mask_by_replacing(text, present, counts)
            if masked is not None:
                return masked
        return self._mask_by_ranges(text, present)

    def _mask_by_ranges(self, text: str, needles: list[str]) -> str:
        """Collect each needle's ranges in order and merge them: memory grows with the number of
        masked groups, and repeating runs (such as a secret "aaa" in "aaaa...") cost a few
        slice comparisons."""
        spans = [_needle_spans(text, needle, self._period(needle)) for needle in needles]
        return _mask_ranges(text, spans[0] if len(spans) == 1 else heapq.merge(*spans))

    def _mask_by_replacing(
        self, text: str, present: list[str], counts: dict[str, int]
    ) -> str | None:
        """The usual case, at ``str.replace`` speed: needles whose occurrences can't overlap each
        other (no border) are replaced one by one, after the rest are masked by ranges.

        Replacing can't find a needle across a "***" (no needle has "*"), so after earlier
        replacements a needle occurs as often as in the original text unless one of its
        occurrences overlapped something already masked. Then this gives up (``None``) and the
        caller masks everything by ranges. When none overlap, replacing gives the same text.
        """
        repeating = [needle for needle in present if self._period(needle) < len(needle)]
        out = self._mask_by_ranges(text, repeating) if repeating else text
        for needle in present:
            size = len(needle)
            if self._periods[needle] < size:
                continue
            expected = counts[needle]
            if size == 3:
                if out.count(needle) != expected:
                    return None
                out = out.replace(needle, "***")
                continue
            replaced = out.replace(needle, "***")
            if len(out) - len(replaced) != expected * (size - 3):
                return None
            out = replaced
        return out
