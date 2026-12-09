"""Queue rules: drain mode, priorities, active run limits and outdated branch runs."""

from __future__ import annotations

import re
import threading
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

# Priorities are whole numbers set by the admin on repositories and tokens.
PRIORITY_MIN = -10
PRIORITY_MAX = 10
# Each priority point counts as this much waiting time. A run with priority 2 goes ahead of
# runs queued up to 20 minutes before it, so every run still reaches the front eventually.
PRIORITY_STEP_SECONDS = 600
MAX_ACTIVE_RUNS_LIMIT = 1000

DRAIN_WAIT_REASON = (
    "Act-CI is draining: new runs start after a restart or when drain mode is turned off"
)

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
# Bare names that may be version tags (v1, 1.2.3, v2.0.0-rc1) are treated as tags.
_VERSION_TAG_RE = re.compile(r"^[vV]?[0-9]")
_BRANCH_NAME_RE = re.compile(r"^[^\x00-\x20\x7f~^:?*\[\\]{1,255}$")
DEFAULT_BRANCH_FALLBACKS = ("main", "master")


class QueueControl:
    """Drain mode: no new runs start, active runs finish, queued runs stay queued.

    Kept in memory on purpose, so a restart always ends drain mode and the queue continues.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._draining = False
        self._since: str | None = None
        self._by: str | None = None

    @property
    def draining(self) -> bool:
        return self._draining

    def set_draining(self, draining: bool, *, by: str) -> bool:
        """Turn drain mode on or off. Returns True if it changed."""
        with self._lock:
            if self._draining == draining:
                return False
            self._draining = draining
            if draining:
                self._since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                self._by = by
            else:
                self._since = None
                self._by = None
            return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"draining": self._draining, "since": self._since, "by": self._by}


def run_priority(row: Any) -> int:
    """A queued run's priority: its repository's plus its token's."""
    total = 0
    for key in ("repo_priority", "token_priority"):
        try:
            value = row[key]
        except (KeyError, IndexError):
            value = None
        if value is not None:
            total += int(value)
    return total


def order_queued_runs(
    rows: Sequence[Any],
    *,
    now: datetime,
    parse_ts: Callable[[str | None], datetime | None],
) -> list[Any]:
    """Order queued runs (already oldest first) by priority, then age.

    Priority works like a head start in waiting time, so with equal priorities the order
    is exactly oldest first, and a low priority run is never held back forever.
    """

    def key(row: Any) -> float:
        created = parse_ts(row["created_at"]) or now
        return created.timestamp() - run_priority(row) * PRIORITY_STEP_SECONDS

    # sorted() is stable, so runs with the same key keep their oldest-first order.
    return sorted(rows, key=key)


class ActiveRunLimits:
    """Counts running runs per repository and token, and checks the limits of a queued run.

    Counts come from runs that are running right now, never from a stored counter, so
    cancels, failed cleanups and restarts can't leave them wrong.
    """

    def __init__(self, running_rows: Sequence[Any]) -> None:
        self.by_repo: Counter[int] = Counter()
        self.by_token: Counter[int] = Counter()
        for r in running_rows:
            if r["repo_id"] is not None:
                self.by_repo[int(r["repo_id"])] += 1
            if r["token_id"] is not None:
                self.by_token[int(r["token_id"])] += 1

    def blocked_reason(self, row: Any) -> str | None:
        repo_limit = row["repo_max_active_runs"]
        if repo_limit is not None and self.by_repo[int(row["repo_id"])] >= int(repo_limit):
            return f"Waiting for this repository's limit of {int(repo_limit)} active runs"
        token_limit = row["token_max_active_runs"]
        if (
            token_limit is not None
            and row["token_id"] is not None
            and self.by_token[int(row["token_id"])] >= int(token_limit)
        ):
            return f"Waiting for this token's limit of {int(token_limit)} active runs"
        return None


def normalize_default_branch(value: str | None) -> str:
    cleaned = (value or "").strip()
    if cleaned.startswith("refs/heads/"):
        cleaned = cleaned[len("refs/heads/") :]
    return cleaned


def is_valid_branch_name(value: str) -> bool:
    return bool(_BRANCH_NAME_RE.match(value)) and not value.startswith("-")


def outdated_branch_name(ref: str | None, default_branch: str | None) -> str | None:
    """The branch name if ``ref`` is a branch whose older runs may be cancelled.

    Returns None for HEAD, main, master, the repository's default branch, tags, commit SHAs
    and anything that may be one of these, because those runs may deploy. When in doubt, it
    says "not a branch".
    """
    if not ref:
        return None
    cleaned = ref.strip()
    if cleaned.startswith("refs/heads/"):
        name = cleaned[len("refs/heads/") :]
    elif cleaned.startswith("refs/") or cleaned.startswith("origin/"):
        return None
    else:
        name = cleaned
        if _SHA_RE.match(name) or _VERSION_TAG_RE.match(name):
            return None
    if not name or name == "HEAD" or not is_valid_branch_name(name):
        return None
    protected = set(DEFAULT_BRANCH_FALLBACKS)
    default = normalize_default_branch(default_branch)
    if default:
        protected.add(default)
    if name in protected:
        return None
    return name
