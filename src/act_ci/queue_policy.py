"""Queue rules: drain mode, priorities, active run limits and outdated branch runs."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

DRAIN_WAIT_REASON = (
    "Act-CI is draining: new runs start after a restart or when drain mode is turned off"
)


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
