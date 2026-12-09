"""Small GitHub REST API client and helpers for Act-CI's optional GitHub integration.

Act-CI only talks to GitHub when an admin turns a GitHub feature on. It uses two separate
tokens, both stored encrypted: a read-only token to list open pull requests, and a token that
can only write commit statuses. Neither is ever given to workflows.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

GITHUB_API_URL = "https://api.github.com"
GITHUB_HOST = "github.com"
USER_AGENT = "act-ci"
API_VERSION = "2022-11-28"
REQUEST_TIMEOUT_SECONDS = 15.0
PULLS_PER_PAGE = 100
MAX_PULL_PAGES = 10

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REF_MAX_LEN = 255
MAX_STATUS_DESCRIPTION = 140


class GitHubError(Exception):
    """A GitHub request failed. Messages never include tokens."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GitHubRateLimited(GitHubError):
    """GitHub asked us to slow down. ``retry_at`` is a ``time.time()`` value."""

    def __init__(self, message: str, retry_at: float, status_code: int | None = None) -> None:
        super().__init__(message, status_code)
        self.retry_at = retry_at


def parse_github_repo(git_url: str | None) -> tuple[str, str] | None:
    """Return (owner, repo) for a github.com clone URL, or None for anything else."""
    url = (git_url or "").strip()
    path = ""
    if url.startswith("git@"):
        host, _, path = url[4:].partition(":")
        if host.lower() != GITHUB_HOST:
            return None
    elif url.startswith(("https://", "http://", "ssh://")):
        parsed = urlparse(url)
        if (parsed.hostname or "").lower() != GITHUB_HOST:
            return None
        if parsed.port not in (None, 22, 443):
            return None
        path = parsed.path
    else:
        return None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or not all(_NAME_RE.match(p) for p in parts):
        return None
    if parts[1] in (".", ".."):
        return None
    return parts[0], parts[1]


def full_name(owner_repo: tuple[str, str]) -> str:
    return f"{owner_repo[0]}/{owner_repo[1]}"


@dataclass(frozen=True)
class PullRequestHead:
    number: int
    head_sha: str
    head_ref: str
    base_ref: str
    head_repo: str
    base_repo: str
    head_repo_id: int | None
    base_repo_id: int | None

    def is_fork_of(self, owner_repo: tuple[str, str]) -> bool:
        """True unless GitHub clearly says the head branch is in this same repository.

        A deleted head repository, a renamed one, or any mismatch counts as a fork.
        """
        expected = full_name(owner_repo).lower()
        if not self.head_repo or self.head_repo.lower() != expected:
            return True
        if self.base_repo and self.base_repo.lower() != expected:
            return True
        if self.head_repo_id is None or self.base_repo_id is None:
            return True
        return self.head_repo_id != self.base_repo_id


def _str_field(obj: Any, key: str) -> str:
    value = obj.get(key) if isinstance(obj, dict) else None
    return value if isinstance(value, str) else ""


def _int_field(obj: Any, key: str) -> int | None:
    value = obj.get(key) if isinstance(obj, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def pull_request_head(obj: Any) -> PullRequestHead | None:
    """Read the fields Act-CI needs from a GitHub pull request object. None if malformed."""
    if not isinstance(obj, dict):
        return None
    number = _int_field(obj, "number")
    head = obj.get("head")
    base = obj.get("base")
    if number is None or number <= 0 or not isinstance(head, dict) or not isinstance(base, dict):
        return None
    sha = _str_field(head, "sha").lower()
    if not SHA_RE.match(sha):
        return None
    head_ref = _str_field(head, "ref")[:_REF_MAX_LEN]
    base_ref = _str_field(base, "ref")[:_REF_MAX_LEN]
    head_repo = head.get("repo")
    base_repo = base.get("repo")
    return PullRequestHead(
        number=number,
        head_sha=sha,
        head_ref=head_ref,
        base_ref=base_ref,
        head_repo=_str_field(head_repo, "full_name"),
        base_repo=_str_field(base_repo, "full_name"),
        head_repo_id=_int_field(head_repo, "id"),
        base_repo_id=_int_field(base_repo, "id"),
    )


def verify_webhook_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Check GitHub's X-Hub-Signature-256 header in constant time."""
    if not secret or not signature_header:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(
        expected.encode("ascii"), signature_header.strip().encode("utf-8", "replace")
    )


def _retry_at(resp: httpx.Response, now: float) -> float | None:
    """When GitHub says we're rate limited, return when to try again."""
    retry_after = resp.headers.get("retry-after")
    if retry_after and retry_after.strip().isdigit():
        return now + max(1, int(retry_after.strip()))
    if resp.headers.get("x-ratelimit-remaining") == "0":
        reset = resp.headers.get("x-ratelimit-reset", "")
        if reset.isdigit():
            return max(now + 1, float(reset))
        return now + 60
    if resp.status_code == 429:
        return now + 60
    return None


class GitHubClient:
    """Async GitHub REST client. Tests pass an ``httpx.MockTransport``."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = GITHUB_API_URL,
    ) -> None:
        self._transport = transport
        self._base_url = base_url.rstrip("/")

    def _headers(self, token: str) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _request(
        self, method: str, path: str, token: str, **kwargs: Any
    ) -> httpx.Response:
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=REQUEST_TIMEOUT_SECONDS,
                follow_redirects=False,
            ) as client:
                resp = await client.request(
                    method, f"{self._base_url}{path}", headers=self._headers(token), **kwargs
                )
        except httpx.HTTPError as exc:
            # The exception text has the URL but never our headers.
            raise GitHubError(f"Could not reach GitHub: {type(exc).__name__}") from None
        if resp.status_code in (403, 429):
            retry_at = _retry_at(resp, time.time())
            if retry_at is not None:
                raise GitHubRateLimited(
                    "GitHub rate limit reached", retry_at, status_code=resp.status_code
                )
        if resp.status_code >= 300:
            raise GitHubError(
                f"GitHub answered {resp.status_code} for {method} {path}",
                status_code=resp.status_code,
            )
        return resp

    async def list_open_pulls(
        self, owner_repo: tuple[str, str], token: str
    ) -> tuple[list[PullRequestHead], bool]:
        """Return (open PR heads, complete). ``complete`` is False if there were too many."""
        owner, repo = owner_repo
        heads: list[PullRequestHead] = []
        for page in range(1, MAX_PULL_PAGES + 1):
            resp = await self._request(
                "GET",
                f"/repos/{owner}/{repo}/pulls",
                token,
                params={"state": "open", "per_page": PULLS_PER_PAGE, "page": page},
            )
            try:
                items = resp.json()
            except ValueError:
                raise GitHubError("GitHub sent a response that isn't JSON") from None
            if not isinstance(items, list):
                raise GitHubError("GitHub sent an unexpected pull request list")
            for item in items:
                head = pull_request_head(item)
                if head is not None:
                    heads.append(head)
            if len(items) < PULLS_PER_PAGE:
                return heads, True
        return heads, False

    async def create_commit_status(
        self,
        owner_repo: tuple[str, str],
        sha: str,
        token: str,
        *,
        state: str,
        context: str,
        description: str,
        target_url: str | None = None,
    ) -> None:
        owner, repo = owner_repo
        body: dict[str, str] = {
            "state": state,
            "context": context,
            "description": description[:MAX_STATUS_DESCRIPTION],
        }
        if target_url:
            body["target_url"] = target_url
        await self._request("POST", f"/repos/{owner}/{repo}/statuses/{sha}", token, json=body)
