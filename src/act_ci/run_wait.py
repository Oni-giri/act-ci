"""Wait for a run to finish in one call (ACT-38).

A waiting caller holds no thread: it sleeps on the event loop until the run's state changes
(``notify``), the time limit passes, the client goes away, or the server drains or shuts down.
Runs can also finish where no notification reaches us (another process, a code path that doesn't
notify), so each waiter also reads the run again every ``recheck_seconds``.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import signal
import time
from types import FrameType
from typing import Any, Awaitable, Callable, Iterator, Literal

from pydantic import BaseModel, Field

from act_ci.db import Database
from act_ci.models import RerunLinkView, ValidationApiError

TERMINAL_STATUSES = frozenset({"passed", "failed", "cancelled", "timed_out"})

# Many MCP clients give up on a tool call after 60-120 s, so the default stays well below that.
DEFAULT_WAIT_SECONDS = 45
DEFAULT_MAX_WAIT_SECONDS = 300
DEFAULT_MAX_WAITERS = 100
MAX_WAITERS_PER_TOKEN = 10
RECHECK_SECONDS = 5.0
MAX_FAILED_STEPS = 20

WaitEnded = Literal[
    "finished", "timeout", "too_many_waiters", "draining", "shutting_down", "disconnected"
]

HINTS: dict[str, str] = {
    "timeout": "The run hasn't finished yet. Call wait_for_run again to keep waiting.",
    "too_many_waiters": (
        "Too many callers are waiting right now, so this call didn't wait. "
        "Check again later with get_run_status or wait_for_run."
    ),
    "draining": (
        "Act-CI is draining, so this queued run won't start until drain mode ends. "
        "Check again later."
    ),
    "shutting_down": "Act-CI is shutting down. Check again after it restarts.",
}

PARTIAL_HINT = (
    "Only some jobs ran in this partial run, so a pass doesn't mean the whole workflow passed."
)
RERUNS_HINT = "Failed jobs of this run were rerun: wait for the runs in reruns for their results."


class FailedStepView(BaseModel):
    step_id: str
    step_name: str
    exit_code: int | None = None


class FailedJobView(BaseModel):
    job_id: str
    job_name: str
    failed_steps: list[FailedStepView]


class RunWaitResult(BaseModel):
    run_id: str
    repo: str
    status: str
    finished: bool
    conclusion: str | None = Field(
        default=None, description="The final status (passed, failed, cancelled, timed_out)."
    )
    exit_code: int | None = None
    error_message: str | None = None
    wait_reason: str | None = None
    queue_seconds: float | None = None
    duration_seconds: float | None = None
    failed_jobs: list[FailedJobView] | None = Field(
        default=None,
        description="Jobs with failed steps (first 20 steps). Hidden from viewers on private runs.",
    )
    timed_out: bool = Field(description="True if the time limit passed before the run finished.")
    wait_ended: WaitEnded
    waited_seconds: float
    timeout_seconds: float = Field(description="The time limit used, after clamping.")
    timeout_clamped: bool = False
    hint: str | None = None
    partial: bool = Field(
        default=False,
        description="True when only some jobs ran, so a pass is not a pass of the whole workflow.",
    )
    job: str | None = Field(default=None, description="The job a partial run ran.")
    rerun_of_run_id: str | None = Field(
        default=None, description="Set when this run reruns a failed job of that run."
    )
    partial_reason: str | None = None
    reruns: list[RerunLinkView] | None = Field(
        default=None,
        description="Runs that rerun this run's failed jobs: wait for those to see their result.",
    )


class RunWaiters:
    """Tracks waiting callers, their limits, and wakes them when a run changes."""

    def __init__(
        self,
        *,
        max_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
        max_waiters: int = DEFAULT_MAX_WAITERS,
        max_per_token: int = MAX_WAITERS_PER_TOKEN,
        recheck_seconds: float = RECHECK_SECONDS,
    ) -> None:
        self.max_seconds = max(0.0, float(max_seconds))
        self.default_seconds = min(float(DEFAULT_WAIT_SECONDS), self.max_seconds)
        self.max_waiters = max(0, int(max_waiters))
        self.max_per_token = max(0, min(int(max_per_token), self.max_waiters))
        self.recheck_seconds = recheck_seconds
        self._events: dict[str, set[asyncio.Event]] = {}
        self._per_key: dict[str, int] = {}
        self._total = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    # ---- limits ----

    def clamp(self, requested: Any) -> tuple[float, bool]:
        """Return the time limit to use and whether it was lowered to the maximum."""
        if requested is None:
            return self.default_seconds, False
        if isinstance(requested, bool) or not isinstance(requested, (int, float)):
            raise ValidationApiError("timeout_seconds must be a number")
        if isinstance(requested, int):
            # JSON integers can be too large for a float: compare them as integers.
            if requested < 0:
                raise ValidationApiError("timeout_seconds must be 0 or more")
            if requested > self.max_seconds:
                return self.max_seconds, True
        value = float(requested)
        if not math.isfinite(value) or value < 0:
            raise ValidationApiError("timeout_seconds must be 0 or more")
        if value > self.max_seconds:
            return self.max_seconds, True
        return value, False

    @property
    def waiting(self) -> int:
        return self._total

    def try_acquire(self, key: str) -> bool:
        if self._total >= self.max_waiters or self._per_key.get(key, 0) >= self.max_per_token:
            return False
        self._total += 1
        self._per_key[key] = self._per_key.get(key, 0) + 1
        return True

    def release(self, key: str) -> None:
        self._total = max(0, self._total - 1)
        left = self._per_key.get(key, 0) - 1
        if left > 0:
            self._per_key[key] = left
        else:
            self._per_key.pop(key, None)

    # ---- wake-ups (safe to call from any thread) ----

    @property
    def closed(self) -> bool:
        return self._closed

    def open(self) -> None:
        self._closed = False

    def close(self) -> None:
        """Server shutdown: every waiter returns now, and new calls don't wait."""
        self._closed = True
        self.wake_all()

    def close_from_signal(self) -> None:
        """Like ``close``, for a signal handler, which may interrupt the event loop itself."""
        self._closed = True
        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._wake_all)

    def notify(self, run_id: str) -> None:
        """A run's state changed: wake its waiters so they read it again."""
        if run_id in self._events:
            self._call_on_loop(self._wake, run_id)

    def wake_all(self) -> None:
        if self._events:
            self._call_on_loop(self._wake_all)

    def _call_on_loop(self, func: Callable[..., None], *args: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            func(*args)
            return
        with contextlib.suppress(RuntimeError):  # the loop closed meanwhile
            loop.call_soon_threadsafe(func, *args)

    def _wake(self, run_id: str) -> None:
        for event in self._events.get(run_id, ()):
            event.set()

    def _wake_all(self) -> None:
        for events in self._events.values():
            for event in events:
                event.set()

    @contextlib.contextmanager
    def _watch(self, run_id: str) -> Iterator[asyncio.Event]:
        self._loop = asyncio.get_running_loop()
        event = asyncio.Event()
        self._events.setdefault(run_id, set()).add(event)
        try:
            yield event
        finally:
            events = self._events.get(run_id)
            if events is not None:
                events.discard(event)
                if not events:
                    del self._events[run_id]

    # ---- waiting ----

    async def wait(
        self,
        row: dict[str, Any],
        *,
        key: str,
        seconds: float,
        read_run: Callable[[str], dict[str, Any] | None],
        draining: Callable[[], bool],
        disconnected: Callable[[], Awaitable[Any]] | None = None,
    ) -> tuple[dict[str, Any] | None, WaitEnded, float]:
        """Wait until the run finishes or the wait ends some other way.

        Returns the run's last row (None if it was deleted), why the wait ended, and how long
        it took. ``disconnected`` makes an awaitable that finishes when the client goes away.
        """
        started = time.monotonic()
        early = self._ended_without_waiting(row, draining)
        if early is not None:
            return row, early, 0.0
        if seconds <= 0:
            return row, "timeout", 0.0
        if not self.try_acquire(key):
            return row, "too_many_waiters", 0.0

        stop: asyncio.Future[Any] | None = (
            asyncio.ensure_future(disconnected()) if disconnected is not None else None
        )
        ended: WaitEnded = "timeout"
        current: dict[str, Any] | None = row
        try:
            with self._watch(str(row["id"])) as event:
                while True:
                    # Clear before reading, so a change during the read isn't missed.
                    event.clear()
                    current = read_run(str(row["id"]))
                    if current is None:
                        break
                    early = self._ended_without_waiting(current, draining)
                    if early is not None:
                        ended = early
                        break
                    remaining = seconds - (time.monotonic() - started)
                    if remaining <= 0:
                        ended = "timeout"
                        break
                    if await self._sleep(event, min(remaining, self.recheck_seconds), stop):
                        ended = "disconnected"
                        break
        finally:
            self.release(key)
            if stop is not None and not stop.done():
                stop.cancel()
        return current, ended, round(time.monotonic() - started, 2)

    def _ended_without_waiting(
        self, row: dict[str, Any], draining: Callable[[], bool]
    ) -> WaitEnded | None:
        if row["status"] in TERMINAL_STATUSES:
            return "finished"
        if self._closed:
            return "shutting_down"
        # Queued runs don't start while draining, so waiting for one would only hold a connection.
        if row["status"] == "queued" and draining():
            return "draining"
        return None

    @staticmethod
    async def _sleep(
        event: asyncio.Event, timeout: float, stop: asyncio.Future[Any] | None
    ) -> bool:
        """Sleep until woken or ``timeout``. Returns True if ``stop`` finished (client gone)."""
        woken = asyncio.ensure_future(event.wait())
        try:
            waiting = {woken} if stop is None else {woken, stop}
            await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            woken.cancel()
        return stop is not None and stop.done()


def waiter_key(token_id: int | None, source: str) -> str:
    """Count waiters per API or MCP token. Callers without a token (the admin) share one key."""
    return f"token:{token_id}" if token_id is not None else f"{source}:no-token"


async def wait_for_disconnect(receive: Callable[[], Awaitable[dict[str, Any]]]) -> None:
    """Return when the HTTP client disconnects. Call only after the request body was read."""
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return


def failed_steps(db: Database, run_id: str, *, timed_out: bool = False) -> list[dict[str, Any]]:
    """The run's first failed steps, without their logs.

    act's own output (``__act__``) isn't a job, so it's left out. In a timed-out run, steps
    that were still running end ``cancelled``; they count as failed, as for reruns (ACT-37).
    """
    statuses = "('failed', 'cancelled')" if timed_out else "('failed')"
    with db.connection(write=False) as conn:
        rows = conn.execute(
            f"""
            SELECT job_id, job_name, step_id, step_name, exit_code
            FROM run_steps
            WHERE run_id = ? AND status IN {statuses} AND job_id != '__act__'
            ORDER BY seq ASC
            LIMIT ?
            """,
            (run_id, MAX_FAILED_STEPS),
        ).fetchall()
    return [dict(r) for r in rows]


def group_failed_steps(
    rows: list[dict[str, Any]], mask: Callable[[str], str]
) -> list[FailedJobView]:
    jobs: dict[str, FailedJobView] = {}
    for r in rows:
        job = jobs.get(r["job_id"])
        if job is None:
            job = jobs[r["job_id"]] = FailedJobView(
                job_id=r["job_id"], job_name=mask(r["job_name"]), failed_steps=[]
            )
        job.failed_steps.append(
            FailedStepView(
                step_id=r["step_id"], step_name=mask(r["step_name"]), exit_code=r["exit_code"]
            )
        )
    return list(jobs.values())


# ---- shutdown signals ----

RELEASE_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def install_release_signal_handlers(waiters: RunWaiters) -> dict[int, Any]:
    """Release waiters as soon as a shutdown signal arrives.

    Uvicorn waits for open requests to finish before the app's shutdown runs, so waiting there
    would hold a stopping server for up to the maximum wait. This wraps the handler that's
    already installed (Uvicorn's) and calls it afterwards. Only works on the main thread.
    """
    previous: dict[int, Any] = {}
    for sig in RELEASE_SIGNALS:
        try:
            old = signal.getsignal(sig)

            def handler(signum: int, frame: FrameType | None, _old: Any = old) -> None:
                waiters.close_from_signal()
                if callable(_old):
                    _old(signum, frame)
                elif _old == signal.SIG_DFL:
                    signal.signal(signum, signal.SIG_DFL)
                    signal.raise_signal(signum)

            signal.signal(sig, handler)
        except (ValueError, OSError, RuntimeError):
            continue  # not the main thread (for example in tests)
        previous[int(sig)] = old
    return previous


def remove_release_signal_handlers(previous: dict[int, Any]) -> None:
    for sig, old in previous.items():
        with contextlib.suppress(ValueError, OSError, RuntimeError, TypeError):
            signal.signal(sig, old)
