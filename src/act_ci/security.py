"""Encryption at rest, token hashing, CSRF tokens, and secret masking."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
from pathlib import Path
from typing import Iterable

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
        if not session_id or len(session_id) != 32:
            return False
        try:
            int(session_id, 16)
            return True
        except ValueError:
            return False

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
        # Longest-first prevents partial-prefix leaks on overlapping secrets
        self._needles = sorted(candidates, key=len, reverse=True)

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
            url_enc = urllib.parse.quote(stripped, safe="")
            if url_enc != stripped:
                out.append(url_enc)
            b64 = base64.b64encode(stripped.encode("utf-8")).decode("ascii")
            out.append(b64)
        return out

    def fingerprint(self) -> str:
        """Changes when the masked values change, without revealing them (for cache keys)."""
        digest = hashlib.sha256()
        for needle in self._needles:
            digest.update(len(needle).to_bytes(8, "big") + needle.encode("utf-8", "replace"))
        return digest.hexdigest()

    def mask(self, text: str | None) -> str:
        if not text:
            return ""
        # Find every occurrence of every needle in the original text, then mask the union of
        # the ranges. Replacing one needle at a time left the rest of an overlapping secret
        # visible ("abc123" and "123xyz" in "abc123xyz" gave "***xyz", ACT-53).
        spans: list[tuple[int, int]] = []
        for needle in self._needles:
            start = text.find(needle)
            while start != -1:
                spans.append((start, start + len(needle)))
                start = text.find(needle, start + 1)
        if not spans:
            return text
        spans.sort()
        merged: list[list[int]] = []
        for start, end in spans:
            if merged and start < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        parts: list[str] = []
        pos = 0
        for start, end in merged:
            parts.append(text[pos:start])
            parts.append("***")
            pos = end
        parts.append(text[pos:])
        return "".join(parts)
