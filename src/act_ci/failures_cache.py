"""Keeps finished runs' failed test summaries, so page views and API or MCP calls don't build
them again (review 4 A1/A2/A3).

A summary reads up to 32 MB of logs and the run's kept reports, inside the shared pool that reads
logs. Once a run has finished, its logs and kept artifacts only change when they're cleared or
deleted, so the summary is kept in memory under a key that changes when they do: the run's status
and end time, the number, total length and last row of its steps' logs, its kept artifact files,
and the secrets that mask it.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Hashable

from act_ci.failed_tests import RunFailuresResponse

MAX_CACHED_RUNS = 64


class RunFailuresCache:
    def __init__(self, max_runs: int = MAX_CACHED_RUNS) -> None:
        self._max_runs = max(1, max_runs)
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[Hashable, RunFailuresResponse]] = OrderedDict()

    def get(self, run_id: str, key: Hashable) -> RunFailuresResponse | None:
        with self._lock:
            item = self._items.get(run_id)
            if item is None or item[0] != key:
                return None
            self._items.move_to_end(run_id)
            return item[1].model_copy(deep=True)

    def put(self, run_id: str, key: Hashable, view: RunFailuresResponse) -> None:
        with self._lock:
            self._items[run_id] = (key, view.model_copy(deep=True))
            self._items.move_to_end(run_id)
            while len(self._items) > self._max_runs:
                self._items.popitem(last=False)

    def forget(self, run_id: str) -> None:
        with self._lock:
            self._items.pop(run_id, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)
