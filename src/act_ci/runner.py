"""Multi-slot nektos/act execution engine against isolated Docker-in-Docker sidecars."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import ipaddress
import json
import logging
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from act_ci import __version__ as ACT_CI_VERSION
from act_ci.artifact_relay import ArtifactRelay, artifact_server_port
from act_ci.artifacts import (
    MIN_FREE_BYTES,
    ArtifactStore,
    artifact_server_enabled,
    folder_use,
    upload_allowance,
)
from act_ci.cache_proxy import ARTIFACTS as ARTIFACT_PROXY
from act_ci.branch_secrets import choose_run_secrets, default_branch_only_keys
from act_ci import github_store
from act_ci.git_refs import is_branch_head
from act_ci.cache_proxy import read_address as read_cache_proxy_address
from act_ci.cache_proxy import socket_path as cache_socket_path
from act_ci.cache_server import CacheServer
from act_ci.cgroup_ctl import (
    MEASUREMENT_SOURCE_CGROUP_V2,
    CgroupCtlClient,
    CgroupCtlError,
    CgroupStats,
    read_host_available_ram_mb,
)
from act_ci.config import Settings
from act_ci.db import Database, utc_now_iso
from act_ci.github import parse_github_repo
from act_ci.github_integration import build_pr_event, github_secret_values
from act_ci.dep_cache import MIB, CacheAccess, DependencyCache, RunCache, cache_access
from act_ci.image_cleanup import (
    IMAGE_INSPECT_FORMAT,
    Image,
    ImageUseWatcher,
    expired_images,
    load_last_used,
    parse_images,
    parse_max_age,
    save_last_used,
    update_last_used,
)
from act_ci.reuse import (
    ReuseInputs,
    compute_reuse_key,
    deployment_reason,
    parse_act_version,
    parse_image_id,
    read_workflow_texts,
    reuse_cutoff_iso,
)
from act_ci.job_network import (
    MAX_NETWORKS,
    JobNetworkError,
    apply_allowed_networks,
    parse_networks,
    tcp_endpoint_of,
)
from act_ci.metrics import (
    MEASUREMENT_SOURCE_SAMPLED,
    DockerStatsSampler,
    SampledRunMetrics,
)
from act_ci.queue_policy import QueueControl
from act_ci import runner_build
from act_ci.runner_build import RunnerBuildError
from act_ci.service import (
    compute_duration_seconds,
    is_disallowed_callback_ip,
    validate_callback_url,
    validate_job_id,
    validate_relative_workspace_path,
)
from act_ci.security import SecretBox, SecretMasker
from act_ci.untrusted import UntrustedCodeRefused, prepare_untrusted_workspace
from act_ci.docker_off import DockerAccessRefused, check_docker_off_workspace

logger = logging.getLogger("act_ci.runner")

# How often expired dependency cache entries are deleted.
CACHE_CLEAN_SECONDS = 3600
# How often expired kept artifacts are deleted (ACT-36).
ARTIFACT_CLEAN_SECONDS = 3600
# How often act's artifact folder is measured while a run uploads to it.
ARTIFACT_WATCH_SECONDS = 2.0

# Docker's output can include warnings. Container IDs and volume names never contain spaces.
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{12,64}")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
_VOLUME_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")

ACT_PLATFORM_LABELS = (
    "ubuntu-latest",
    "ubuntu-24.04",
    "ubuntu-22.04",
    "ubuntu-20.04",
)


def _matching_lines(pattern: re.Pattern[str], output: str) -> list[str]:
    return [line for line in map(str.strip, output.splitlines()) if pattern.fullmatch(line)]


@dataclass
class Slot:
    slot_id: str
    docker_host: str
    cache_dir: Path
    workspace_root: Path
    temp_root: Path
    cgroup_ctl_dir: Path | None = None
    slot_index: int = 0

    def ensure_dirs(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.cache_dir / "actions").mkdir(parents=True, exist_ok=True)
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.temp_root.mkdir(parents=True, exist_ok=True)

    @property
    def images_last_used_path(self) -> Path:
        # Jobs can't reach this folder. It's separate for each slot, like the images.
        return self.cache_dir.parent / "images-last-used.json"

    @property
    def images_first_seen_path(self) -> Path:
        """Where versions before ACT-28 kept the times. Read once, then removed."""
        return self.cache_dir.parent / "images-first-seen.json"

    @property
    def runner_images_path(self) -> Path:
        """The runner images Act-CI built on this slot (ACT-41). Jobs can't reach this folder."""
        return self.cache_dir.parent / "runner-images.json"

    @property
    def cgroup_ctl(self) -> CgroupCtlClient | None:
        if self.cgroup_ctl_dir is None:
            return None
        return CgroupCtlClient(self.cgroup_ctl_dir)


@dataclass
class SlotState:
    slot: Slot
    active_run_id: str | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    healthy: bool = True
    unhealthy_reason: str | None = None
    stuck_run_id: str | None = None
    pruning: bool = False
    remote_refs: str = ""  # the Git server's refs, read just after checkout
    cache: ActiveRunCache | None = None
    # How the active run's jobs reach act's artifact server through the slot's proxy (ACT-36).
    artifact_url: str | None = None


@dataclass(frozen=True)
class ActiveRunCache:
    server: CacheServer
    run: RunCache
    url: str  # given to jobs as ACTIONS_CACHE_URL; it contains the token


def parse_act_json_line(line: str) -> dict[str, Any] | None:
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def map_act_json_event(event: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized (job_id, job_name, step_id, step_name, stage, status, exit_code, text)."""
    job_id = str(event.get("jobID") or event.get("job") or "__workflow__")
    job_name = str(event.get("job") or event.get("jobID") or "Workflow")
    stage = str(event.get("stage") or "Main")
    step_name = str(event.get("step") or "")
    raw_stepid = event.get("stepID") or event.get("stepid")
    if isinstance(raw_stepid, list):
        step_id_raw = "/".join(str(x) for x in raw_stepid) or step_name or "__job__"
    else:
        step_id_raw = str(raw_stepid or step_name or "__job__")
    if stage and stage != "Main" and step_id_raw != "__job__":
        step_id = f"{stage}:{step_id_raw}"
    else:
        step_id = step_id_raw
    if not step_name:
        step_name = "Job Setup / Summary"

    execution_result = str(
        event.get("executionResult")
        or event.get("stepResult")
        or event.get("jobResult")
        or ""
    ).lower()
    raw_output = bool(event.get("raw_output") or event.get("rawOutput"))
    msg = str(event.get("msg") or "")

    status: str | None = None
    exit_code: int | None = None
    if execution_result in ("success", "passed"):
        status = "passed"
        exit_code = 0
    elif execution_result in ("failure", "failed"):
        status = "failed"
        exit_code = 1
    elif execution_result == "skipped":
        status = "skipped"
        exit_code = 0
    elif execution_result in ("cancelled", "canceled"):
        status = "cancelled"

    append_text = ""
    if raw_output:
        append_text = msg if msg.endswith("\n") else f"{msg}\n"
    elif msg:
        # Useful lifecycle line from act (pulling image, starting step, result, error)
        level = str(event.get("level") or "info")
        if level in ("error", "warning") or not msg.startswith("  "):
            append_text = msg if msg.endswith("\n") else f"{msg}\n"

    return {
        "job_id": job_id,
        "job_name": job_name,
        "step_id": step_id,
        "step_name": step_name,
        "stage": stage,
        "status": status,
        "exit_code": exit_code,
        "append_text": append_text,
        "timestamp": event.get("time") if isinstance(event.get("time"), str) else None,
    }


def _escape_secret_file_value(val: str) -> str:
    """Format a dotenv/act secret-file value, supporting multiline values safely."""
    if "\n" in val or '"' in val or "'" in val or " " in val or "#" in val:
        escaped = (
            val.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
        return f'"{escaped}"'
    return val


class RunnerWorker:
    """Manages one or more dedicated DinD slots, resource-aware scheduling, cancellation, and pruning."""

    def __init__(
        self,
        db: Database,
        secret_box: SecretBox,
        settings: Settings,
    ) -> None:
        self.db = db
        self.secret_box = secret_box
        self.settings = settings
        hosts = settings.effective_docker_hosts()
        ctl_dirs = settings.effective_cgroup_ctl_dirs()
        self.slots: list[SlotState] = []
        for idx, host in enumerate(hosts):
            cache_dir, ws_root, tmp_root = settings.slot_dirs(idx)
            slot = Slot(
                slot_id=f"slot-{idx}",
                docker_host=host,
                cache_dir=cache_dir,
                workspace_root=ws_root,
                temp_root=tmp_root,
                cgroup_ctl_dir=ctl_dirs[idx] if idx < len(ctl_dirs) else None,
                slot_index=idx,
            )
            self.slots.append(SlotState(slot=slot))
        self._slots_by_id: dict[str, SlotState] = {
            st.slot.slot_id: st for st in self.slots
        }
        self.dep_cache = DependencyCache(
            settings.dependency_cache_dir, settings.cache_max_mb * MIB
        )
        self._cache_servers: dict[str, CacheServer] = {}
        self._cache_servers_lock = threading.Lock()
        self._cache_clean_task: asyncio.Task[None] | None = None
        self.artifacts = ArtifactStore.from_settings(settings, db)
        self._artifact_clean_task: asyncio.Task[None] | None = None
        self._artifact_relays: dict[str, ArtifactRelay] = {}
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._prune_task: asyncio.Task[None] | None = None
        self._callback_tasks: set[asyncio.Task[None]] = set()
        self._inflight_callback_runs: set[str] = set()
        self._callback_semaphore = asyncio.Semaphore(5)
        self._act_version_cache: str | None = None
        # Set by create_app; while it says "draining", no new runs start.
        self.queue_control: QueueControl | None = None

    @property
    def slot(self) -> Slot:
        return self.slots[0].slot

    def healthy_slot_ids(self) -> list[str]:
        return [st.slot.slot_id for st in self.slots if st.healthy]

    def available_healthy_slot_ids(self) -> list[str]:
        return [
            st.slot.slot_id
            for st in self.slots
            if st.healthy and st.task is None and st.active_run_id is None and not st.pruning
        ]

    def slot_statuses(self) -> list[dict[str, Any]]:
        """What each slot is doing right now, for the admin pages.

        ``state`` is ``off`` (runner not started), ``unavailable``, ``busy``, ``cleaning``
        or ``ready``. ``run_id`` is set for a busy slot, ``detail`` explains the state.
        """
        worker_running = self._worker_task is not None and not self._worker_task.done()
        statuses: list[dict[str, Any]] = []
        for st in self.slots:
            run_id: str | None = None
            if not worker_running:
                state, detail = "off", "The runner is not running, so no runs start"
            elif not st.healthy:
                state = "unavailable"
                detail = st.unhealthy_reason or "Failed a health check"
                run_id = st.stuck_run_id
            elif st.active_run_id is not None or st.task is not None:
                state, detail = "busy", "Running a workflow"
                run_id = st.active_run_id
            elif st.pruning:
                state, detail = "cleaning", "Removing old images"
            else:
                state, detail = "ready", "Waiting for a run"
            statuses.append(
                {"slot_id": st.slot.slot_id, "state": state, "detail": detail, "run_id": run_id}
            )
        return statuses

    def forget_repo_runner_images(self, repo_id: int) -> int:
        """A repository was removed: forget the runner images built for it (ACT-41)."""
        removed = 0
        for state in self.slots:
            try:
                removed += runner_build.forget_repo_images(
                    state.slot.runner_images_path, repo_id
                )
            except OSError as exc:
                logger.warning("Could not update %s: %s", state.slot.runner_images_path, exc)
        return removed

    def busy_slot_count(self) -> int:
        """Slots still running or cleaning up after a run."""
        return sum(1 for st in self.slots if st.task is not None or st.active_run_id is not None)

    def _claim_next(self, avail_ids: list[str]) -> dict[str, Any] | None:
        """Claim the next run for a free slot, unless drain mode is on."""
        if self.queue_control is not None and self.queue_control.draining:
            return None
        return self.db.claim_next_run(
            healthy_slots=avail_ids,
            ram_budget_mb=self.settings.ram_budget_mb,
            cpu_budget=self.settings.cpu_budget,
            default_run_ram_mb=self.settings.default_run_ram_mb,
            default_run_cpus=self.settings.default_run_cpus,
            max_skip_wait_seconds=self.settings.max_skip_wait_seconds,
            live_available_ram_mb=self.get_live_available_ram_mb(),
            allow_dind_jobs_enabled=self.settings.allow_dind_jobs,
        )

    def get_live_available_ram_mb(self) -> int | None:
        if not self.settings.budgets_enabled or not self.settings.check_live_host_ram:
            return None
        avail = read_host_available_ram_mb()
        if avail is None:
            return None
        return max(0, avail - self.settings.live_ram_headroom_mb)

    def notify_enqueued(self) -> None:
        self._wake_event.set()

    def notify_cancel(self, run_id: str) -> None:
        for st in self.slots:
            if st.active_run_id == run_id:
                st.cancel_event.set()
        self._wake_event.set()

    def schedule_callback(
        self, callback_url: str | None, run_id: str, status: str
    ) -> None:
        """Schedule asynchronous callback delivery without blocking a runner slot."""
        if not callback_url or run_id in self._inflight_callback_runs:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._wake_event.set()
            return
        self._inflight_callback_runs.add(run_id)

        async def _bounded_deliver() -> None:
            try:
                async with self._callback_semaphore:
                    await self._deliver_callback(callback_url, run_id, status)
            finally:
                self._inflight_callback_runs.discard(run_id)

        task = loop.create_task(
            _bounded_deliver(),
            name=f"act-ci-callback-{run_id}",
        )
        self._callback_tasks.add(task)
        task.add_done_callback(self._callback_tasks.discard)

    async def deliver_pending_callbacks(self) -> None:
        """Schedule callbacks for finished runs whose callback has not yet been claimed."""
        pending = self.db.list_runs_needing_callback(limit=50)
        for item in pending:
            self.schedule_callback(
                item.get("callback_url"), item["id"], item["status"]
            )

    @staticmethod
    async def _read_cgroup_stats(ctl: Any, run_id: str, slot: Slot) -> CgroupStats | None:
        try:
            return await ctl.stats()
        except Exception as exc:
            logger.warning(
                "Failed reading cgroup stats for %s on %s: %s", run_id, slot.slot_id, exc
            )
            return None

    async def _cleanup_and_reset_slot(self, slot_state: SlotState) -> bool:
        """Clean containers and reset cgroup limits for one slot. Returns True if healthy."""
        slot = slot_state.slot
        containers_ok = await self._cleanup_slot_daemon_containers(
            slot=slot, ignore_errors=False
        )
        ctl_ok = True
        ctl = slot.cgroup_ctl
        if ctl is not None:
            if self.settings.budgets_enabled:
                try:
                    await ctl.reset()
                except CgroupCtlError as exc:
                    logger.warning("Cgroup reset failed on %s: %s", slot.slot_id, exc)
                    ctl_ok = False
            elif ctl.fifo_path.exists():
                # Best-effort reset so disabling budgets after a budgeted restart does
                # not leave stale memory.max / cpu.max limits behind in the sidecar.
                try:
                    await ctl.reset()
                except CgroupCtlError as exc:
                    logger.debug(
                        "Best-effort cgroup reset skipped on %s (budgets disabled): %s",
                        slot.slot_id,
                        exc,
                    )
        return containers_ok and ctl_ok

    async def _recover_unhealthy_slots(self) -> None:
        for st in self.slots:
            if st.healthy or st.task is not None or st.active_run_id is not None or st.pruning:
                continue
            ok = await self._cleanup_and_reset_slot(st)
            if ok:
                logger.info("Slot %s recovered and passed cleanup health check", st.slot.slot_id)
                self.db.release_slot_reservations(st.slot.slot_id)
                st.healthy = True
                st.unhealthy_reason = None
                st.stuck_run_id = None

    async def start(self) -> None:
        recovered = self.db.recover_interrupted_runs()
        if recovered:
            logger.warning("Recovered interrupted runs on startup: %s", recovered)
        self.db.release_orphan_reservations([st.slot.slot_id for st in self.slots])

        active_res = self.db.list_active_reservations()
        reserved_by_slot: dict[str, str] = {}
        for r in active_res:
            sid = r.get("slot_id")
            if sid:
                reserved_by_slot[str(sid)] = str(r["run_id"])

        await asyncio.to_thread(self.dep_cache.start, self._repo_cache_keys())

        for st in self.slots:
            st.slot.ensure_dirs()
            self._clear_directory_children(st.slot.workspace_root)
            self._clear_directory_children(st.slot.temp_root)
            clean_ok = await self._cleanup_and_reset_slot(st)
            if clean_ok:
                self.db.release_slot_reservations(st.slot.slot_id)
                st.healthy = True
                st.unhealthy_reason = None
                st.stuck_run_id = None
            else:
                st.healthy = False
                st.unhealthy_reason = "Startup cleanup failed; holding reservation until slot recovers"
                st.stuck_run_id = reserved_by_slot.get(st.slot.slot_id)
                logger.error(
                    "Slot %s failed startup cleanup; marked unhealthy until recovery",
                    st.slot.slot_id,
                )

        self._stop_event.clear()
        self._wake_event.set()
        self._worker_task = asyncio.create_task(self._worker_loop(), name="act-ci-scheduler")
        if self.settings.prune_interval_seconds > 0:
            self._prune_task = asyncio.create_task(
                self._prune_loop(), name="act-ci-image-pruner"
            )
        if self.dep_cache.enabled:
            self._cache_clean_task = asyncio.create_task(
                self._cache_clean_loop(), name="act-ci-cache-cleaner"
            )
        self._artifact_clean_task = asyncio.create_task(
            self._artifact_clean_loop(), name="act-ci-artifact-cleaner"
        )

    async def stop(self) -> None:
        self._stop_event.set()
        for st in self.slots:
            st.cancel_event.set()
        self._wake_event.set()

        for task in (
            self._worker_task,
            self._prune_task,
            self._cache_clean_task,
            self._artifact_clean_task,
        ):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        slot_tasks = [st.task for st in self.slots if st.task is not None]
        if slot_tasks:
            # Give active slot tasks a brief grace period to notice cancel_event and
            # perform clean container teardown before force-cancelling.
            _, pending = await asyncio.wait(slot_tasks, timeout=3.0)
            for task in pending:
                task.cancel()
            for task in slot_tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

        for task in list(self._callback_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        for st in self.slots:
            st.task = None
            st.active_run_id = None
            st.pruning = False
            st.cancel_event.clear()
        self._worker_task = None
        self._prune_task = None
        self._cache_clean_task = None
        self._artifact_clean_task = None
        relays, self._artifact_relays = list(self._artifact_relays.values()), {}
        for relay in relays:
            await relay.close()
        await asyncio.to_thread(self._close_cache_servers)
        self._callback_tasks.clear()
        self._inflight_callback_runs.clear()

    async def _execute_on_slot(
        self, slot_state: SlotState, run_row: dict[str, Any]
    ) -> None:
        run_id = run_row["id"]
        try:
            await self.execute_claimed_run(
                run_row, slot_state=slot_state, defer_callback=True
            )
        except asyncio.CancelledError:
            cur_row = self.db.get_run(run_id)
            if cur_row and cur_row["status"] == "running":
                self.db.finish_run(
                    run_id,
                    status="cancelled",
                    exit_code=-1,
                    error_message="Run interrupted by shutdown",
                )
                slot_state.healthy = False
                slot_state.unhealthy_reason = (
                    f"Shutdown interrupted cleanup for {run_id}; holding reservation until recovery"
                )
                slot_state.stuck_run_id = run_id
            raise
        except Exception as exc:
            logger.exception(
                "Unhandled error in runner for %s on %s: %s",
                run_id,
                slot_state.slot.slot_id,
                exc,
            )
            self.db.finish_run(
                run_id,
                status="failed",
                exit_code=-1,
                error_message="Internal runner error",
            )
            clean_ok = await self._cleanup_and_reset_slot(slot_state)
            if clean_ok:
                self.db.release_run_reservation(run_id)
            else:
                slot_state.healthy = False
                slot_state.unhealthy_reason = "Cleanup failed after internal runner error"
                slot_state.stuck_run_id = run_id
            self.schedule_callback(run_row.get("callback_url"), run_id, "failed")
        finally:
            if slot_state.task is asyncio.current_task():
                slot_state.active_run_id = None
                slot_state.cancel_event.clear()
                slot_state.task = None
            self._wake_event.set()

    async def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.deliver_pending_callbacks()
                await self._recover_unhealthy_slots()

                claimed_any = False
                while not self._stop_event.is_set():
                    avail_ids = self.available_healthy_slot_ids()
                    if not avail_ids:
                        break
                    run_row = self._claim_next(avail_ids)
                    if run_row is None:
                        break
                    slot_id = str(run_row.get("assigned_slot") or "")
                    slot_state = self._slots_by_id.get(slot_id)
                    if slot_state is None:
                        logger.error(
                            "Scheduler assigned unknown slot %r for run %s; failing run",
                            slot_id,
                            run_row["id"],
                        )
                        self.db.finish_run(
                            run_row["id"],
                            status="failed",
                            exit_code=-1,
                            error_message="Internal scheduler error: unknown slot",
                        )
                        self.db.release_run_reservation(run_row["id"])
                        continue
                    claimed_any = True
                    slot_state.active_run_id = run_row["id"]
                    slot_state.cancel_event.clear()
                    if run_row.get("cancel_requested"):
                        slot_state.cancel_event.set()
                    slot_state.task = asyncio.create_task(
                        self._execute_on_slot(slot_state, run_row),
                        name=f"act-ci-{slot_id}-{run_row['id']}",
                    )

                if claimed_any:
                    continue

                self._wake_event.clear()
                pending_cbs = self.db.list_runs_needing_callback(limit=50)
                if any(item["id"] not in self._inflight_callback_runs for item in pending_cbs):
                    continue
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error in scheduler worker loop; backing off 1s")
                await asyncio.sleep(1.0)

    async def _prune_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(self.settings.prune_interval_seconds)
            except asyncio.CancelledError:
                break
            for st in self.slots:
                if (
                    st.active_run_id is None
                    and st.task is None
                    and st.healthy
                    and not st.pruning
                ):
                    st.pruning = True
                    try:
                        await self.prune_old_images(slot=st.slot)
                    finally:
                        st.pruning = False
                        self._wake_event.set()

    def _repo_cache_keys(self) -> set[str]:
        return {
            DependencyCache.repo_key(repo["id"], repo["git_url"]) for repo in self.db.list_repos()
        }

    async def _open_run_cache(
        self,
        *,
        run_row: dict[str, Any],
        repo_row: dict[str, Any],
        commit_sha: str,
        slot_state: SlotState,
    ) -> ActiveRunCache | None:
        """Give the run a cache. If there's a problem, the run goes ahead without one."""
        access = self._cache_plan(run_row, commit_sha, slot_state, untrusted=False)
        if access is None:
            return None
        if not access.usable:
            logger.info("Run %s can't use the dependency cache", run_row["id"])
            return None

        def start() -> ActiveRunCache | None:
            try:
                server = self._slot_cache_server(slot_state)
            except OSError as exc:
                logger.warning("Run %s won't use the dependency cache: %s", run_row["id"], exc)
                return None
            base_url = self._cache_base_url(slot_state, server) if server else None
            if server is None or base_url is None:
                logger.warning(
                    "Run %s won't use the dependency cache: %s",
                    run_row["id"],
                    self._cache_problem_for(slot_state),
                )
                return None
            run = self.dep_cache.open_run(
                repo_id=repo_row["id"],
                git_url=repo_row["git_url"],
                run_id=run_row["id"],
                access=access,
            )
            if run is None:
                return None
            return ActiveRunCache(server, run, server.add_run(run, base_url))

        return await asyncio.to_thread(start)

    async def _let_jobs_reach_the_cache(
        self, slot_state: SlotState, allowed_networks: list[str]
    ) -> None:
        """Open the job firewall for the cache's address and port only (ACT-30 with ACT-11).

        The cache proxy sits on the slot's jobs network, a private address the firewall blocks.
        If the sidecar can't add the exception, the run goes on without a cache; if it then
        can't go back to the run's own rules either, the run stops, as for any firewall problem.
        """
        cache = slot_state.cache
        assert cache is not None
        endpoint = tcp_endpoint_of(cache.url)
        others = self._artifact_endpoints(slot_state)  # ACT-36
        if endpoint is None:
            if others:
                await self._let_jobs_reach_artifacts(slot_state, allowed_networks)
            return  # a public or unusual address: the firewall doesn't block it
        docker_host = slot_state.slot.docker_host
        try:
            await apply_allowed_networks(
                docker_host, allowed_networks, tcp_endpoints=[endpoint, *others]
            )
            return
        except JobNetworkError as exc:
            logger.warning(
                "Run %s won't use the dependency cache: %s", cache.run.run_id, exc
            )
        slot_state.cache = None
        await asyncio.to_thread(self._close_run_cache, cache, save=False)
        await apply_allowed_networks(docker_host, allowed_networks, tcp_endpoints=others)

    @staticmethod
    def _artifact_endpoints(slot_state: SlotState) -> list[str]:
        endpoint = tcp_endpoint_of(slot_state.artifact_url)
        return [endpoint] if endpoint else []

    async def _let_jobs_reach_artifacts(
        self, slot_state: SlotState, allowed_networks: list[str]
    ) -> None:
        """Open the job firewall for the artifact proxy's address and port only (ACT-36).

        If the sidecar can't add the exception, jobs can't upload artifacts; if it then can't go
        back to the run's own rules either, the run stops, as for any firewall problem.
        """
        endpoints = self._artifact_endpoints(slot_state)
        if not endpoints:
            return
        docker_host = slot_state.slot.docker_host
        try:
            await apply_allowed_networks(docker_host, allowed_networks, tcp_endpoints=endpoints)
            return
        except JobNetworkError as exc:
            logger.warning("Jobs can't upload artifacts in %s: %s", slot_state.active_run_id, exc)
        slot_state.artifact_url = None
        await apply_allowed_networks(docker_host, allowed_networks)

    async def _artifact_proxy_url(
        self, run_id: str, slot_state: SlotState, *, untrusted: bool
    ) -> str | None:
        """How this run's jobs reach act's artifact server, or None to leave it to act (ACT-36).

        Only while keeping artifacts is on, and only with the shared proxy folder
        (``ACT_CI_CACHE_DIR``, as in the Compose files). Fork pull request code gets no network
        exceptions (ACT-3), so it can't upload artifacts.
        """
        folder = self.settings.cache_dir
        if not self.artifacts.enabled or folder is None or untrusted:
            return None
        slot = slot_state.slot
        problem = ""
        try:
            await self._slot_artifact_relay(slot_state)
            address = await asyncio.to_thread(
                read_cache_proxy_address, folder, slot.slot_index, ARTIFACT_PROXY
            )
            if address is None:
                problem = (
                    "the slot's artifact proxy isn't running. In Compose, add the "
                    "artifacts profile (COMPOSE_PROFILES=artifacts)."
                )
        except OSError as exc:
            address, problem = None, f"Act-CI couldn't listen for it: {exc}"
        if address is None:
            self._append_system_step(
                run_id,
                step_id="artifacts-network",
                step_name="Artifacts",
                status="passed",
                exit_code=0,
                text=f"Jobs can't upload artifacts in this run: {problem}\n",
            )
            return None
        return f"http://{address}"

    async def _slot_artifact_relay(self, slot_state: SlotState) -> ArtifactRelay:
        """The slot's relay to act's artifact server, started the first time it's needed."""
        slot = slot_state.slot
        relay = self._artifact_relays.get(slot.slot_id)
        if relay is None:
            assert self.settings.cache_dir is not None
            relay = ArtifactRelay(
                cache_socket_path(self.settings.cache_dir, slot.slot_index, ARTIFACT_PROXY),
                artifact_server_port(slot.slot_index),
            )
            await relay.start()
            self._artifact_relays[slot.slot_id] = relay
        return relay

    def _cache_plan(
        self,
        run_row: dict[str, Any],
        commit_sha: str,
        slot_state: SlotState,
        untrusted: bool,
    ) -> CacheAccess | None:
        """What the run may do with the dependency cache, or None if it gets no cache."""
        if not self.dep_cache.enabled or untrusted:
            return None
        return cache_access(
            slot_state.remote_refs,
            commit_sha,
            changed=bool(run_row.get("has_overlay") or run_row.get("has_replacement_workflow")),
            requested_ref=run_row.get("requested_ref"),
        )

    def _close_run_cache(self, cache: ActiveRunCache, *, save: bool) -> None:
        # Stop serving the run first, so nothing can change while the entries are saved.
        stopped = cache.server.remove_run(cache.run)
        if not stopped:
            logger.warning("%s is still using its cache, so it won't be saved", cache.run.run_id)
        self.dep_cache.close_run(cache.run, save=save and stopped)

    def _slot_cache_server(self, slot_state: SlotState) -> CacheServer | None:
        """The slot's cache server, started the first time it's needed. Call from a thread."""
        with self._cache_servers_lock:
            slot_id = slot_state.slot.slot_id
            server = self._cache_servers.get(slot_id)
            if server is None:
                if self.settings.cache_address:
                    server = CacheServer(address=self.settings.cache_address)
                elif self.settings.cache_dir is not None:
                    self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
                    path = cache_socket_path(self.settings.cache_dir, slot_state.slot.slot_index)
                    server = CacheServer(socket_path=path)
                else:
                    return None
                self._cache_servers[slot_id] = server
            return server

    def _cache_base_url(self, slot_state: SlotState, server: CacheServer) -> str | None:
        """How the slot's jobs reach its cache server. Reads a file, so call it from a thread."""
        if server.port is not None:
            return f"http://{self.settings.cache_address}:{server.port}"
        assert self.settings.cache_dir is not None
        address = read_cache_proxy_address(self.settings.cache_dir, slot_state.slot.slot_index)
        return f"http://{address}" if address else None

    def _cache_problem_for(self, slot_state: SlotState) -> str | None:
        if self.settings.cache_address:
            return None
        if self.settings.cache_dir is None:
            return "set ACT_CI_CACHE_DIR and start the cache proxy, or set ACT_CI_CACHE_ADDRESS"
        index = slot_state.slot.slot_index
        if read_cache_proxy_address(self.settings.cache_dir, index) is None:
            return f"the cache proxy for slot {index} isn't running"
        return None

    def cache_problem(self) -> str | None:
        """Why jobs can't reach the cache, or None. Reads files, so call it from a thread."""
        for slot_state in self.slots:
            problem = self._cache_problem_for(slot_state)
            if problem is not None:
                return problem
        return None

    def _close_cache_servers(self) -> None:
        with self._cache_servers_lock:
            servers, self._cache_servers = list(self._cache_servers.values()), {}
        for server in servers:
            server.close()

    async def _cache_clean_loop(self) -> None:
        """Delete expired entries on its own schedule, even if image cleanup is off."""
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(CACHE_CLEAN_SECONDS)
            except asyncio.CancelledError:
                break
            try:
                await asyncio.to_thread(self.dep_cache.clean, self._repo_cache_keys())
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Could not clean the dependency cache: %s", exc)

    async def _artifact_clean_loop(self) -> None:
        """Delete expired kept artifacts, now and then every hour (ACT-36)."""
        while not self._stop_event.is_set():
            try:
                stats = await asyncio.to_thread(self.artifacts.clean)
                if any(stats.values()):
                    logger.info("Deleted kept artifacts: %s", stats)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Could not clean kept artifacts: %s", exc)
            try:
                await asyncio.sleep(ARTIFACT_CLEAN_SECONDS)
            except asyncio.CancelledError:
                break

    async def _keep_run_artifacts(
        self, run_id: str, run_tmp_dir: Path, *, untrusted: bool = False
    ) -> None:
        """Copy the run's uploaded artifacts out of its temporary folder (ACT-36). Problems
        are logged and noted on the run, and never change its result.

        Fork pull request runs (and reruns of them) keep nothing: their jobs get no route to the
        artifact proxy, and anything they left in act's folder is untrusted (ACT-3).
        """
        source = run_tmp_dir / "artifacts"
        if not self.artifacts.enabled or not source.is_dir():
            return
        if untrusted:
            try:
                uploaded = any(source.iterdir())
            except OSError:
                uploaded = False
            if uploaded:
                with contextlib.suppress(Exception):
                    self._append_system_step(
                        run_id,
                        step_id="artifacts",
                        step_name="Keep artifacts",
                        status="skipped",
                        exit_code=None,
                        text="Fork pull request runs don't keep artifacts.\n",
                    )
            return
        try:
            result = await asyncio.to_thread(self.artifacts.collect, run_id, source)
            text = result.summary()
        except asyncio.CancelledError:
            # Act-CI is stopping. Don't skip the cleanup that follows this in the run's
            # ``finally``: carry on, and let the copy end on its own.
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
            logger.warning("Stopped waiting for the artifacts of %s to be kept", run_id)
            return
        except Exception as exc:  # noqa: BLE001 - the run must still finish
            logger.warning("Could not keep the artifacts of %s: %s", run_id, exc)
            text = f"Couldn't keep this run's artifacts: {exc}\n"
        if not text:
            return
        with contextlib.suppress(Exception):
            self._append_system_step(
                run_id,
                step_id="artifacts",
                step_name="Keep artifacts",
                status="passed",
                exit_code=0,
                text=text,
            )

    async def prune_old_images(self, slot: Slot | None = None) -> tuple[int, str]:
        """Delete old unused images and build cache on one slot's Docker daemon.

        Workflows that run ``docker build`` inside the slot leave BuildKit cache behind, which
        deleting images doesn't remove, so it's pruned separately.
        """
        target_slot = slot or self.slot
        docker = self.settings.docker_binary
        if not shutil.which(docker):
            return 0, "docker binary not installed; skipping prune"
        image_rc, image_out = await self._delete_expired_images(target_slot)
        builder_rc, builder_out = await self._run_short_cmd(
            [
                docker, "-H", target_slot.docker_host,
                "builder", "prune", "-af", "--filter", f"until={self.settings.prune_until}",
            ],
            timeout=120.0,
        )
        rc = image_rc or builder_rc
        return rc, f"{image_out}{builder_out}"

    async def _delete_expired_images(self, slot: Slot) -> tuple[int, str]:
        """Delete images no run has used for longer than ``prune_until``.

        An image no run has used yet counts from when Act-CI first saw it.

        If Docker can't list the images or containers, nothing is deleted.
        """
        docker = [self.settings.docker_binary, "-H", slot.docker_host]
        rc, out = await self._run_short_cmd([*docker, "image", "ls", "-q", "--no-trunc"])
        if rc != 0:
            return rc, out
        listed = set(_matching_lines(_IMAGE_ID_RE, out))
        images: list[Image] = []
        if listed:
            rc, out = await self._run_short_cmd(
                [
                    *docker, "image", "inspect",
                    "--format", IMAGE_INSPECT_FORMAT, *sorted(listed),
                ]
            )
            if rc != 0:
                return rc, out
            images = parse_images(out)

        rc, out = await self._run_short_cmd([*docker, "ps", "-aq", "--no-trunc"])
        if rc != 0:
            return rc, out
        in_use: set[str] = set()
        container_ids = _matching_lines(_CONTAINER_ID_RE, out)
        if container_ids:
            rc, out = await self._run_short_cmd(
                [*docker, "container", "inspect", "--format", "{{.Image}}", *container_ids]
            )
            if rc != 0:
                return rc, out
            used = _matching_lines(_IMAGE_ID_RE, out)
            if len(used) != len(container_ids):
                return 1, f"Could not tell which images are in use: {out}"
            in_use = set(used)

        now = time.time()
        path, legacy_path = slot.images_last_used_path, slot.images_first_seen_path
        last_used = update_last_used(
            load_last_used(path, legacy_path), listed, now=now, used=in_use
        )
        try:
            save_last_used(path, last_used, legacy_path=legacy_path)
        except OSError as exc:
            return 1, f"Could not save {path}: {exc}\n"

        failed, outputs = 0, []
        max_age = parse_max_age(self.settings.prune_until)
        for image in expired_images(images, last_used, in_use, now=now, max_age=max_age):
            # No --force, so Docker still refuses to delete an image a container is using.
            rm_rc, rm_out = await self._run_short_cmd(
                [*docker, "image", "rm", *image.refs], timeout=120.0
            )
            failed = failed or rm_rc
            outputs.append(rm_out)
        return failed, "".join(outputs)

    async def _record_image_use(self, slot: Slot, refs: set[str]) -> None:
        """Note that a run used these images, so cleanup keeps them for ``prune_until``.

        Never raises: if this fails, the images just keep their earlier time.
        """
        docker = self.settings.docker_binary
        if not refs or not shutil.which(docker):
            return
        try:
            # An image deleted since then makes this fail, but the others are still printed.
            _rc, out = await self._run_short_cmd(
                [
                    docker, "-H", slot.docker_host,
                    "image", "inspect", "--format", "{{.Id}}", "--", *sorted(refs),
                ]
            )
            used = set(_matching_lines(_IMAGE_ID_RE, out))
            if not used:
                return
            now = time.time()
            path, legacy_path = slot.images_last_used_path, slot.images_first_seen_path
            last_used = load_last_used(path, legacy_path)
            last_used.update(dict.fromkeys(used, now))
            save_last_used(path, last_used, legacy_path=legacy_path)
        except Exception as exc:
            logger.warning("Could not note the images used on %s: %s", slot.slot_id, exc)

    def _create_stats_sampler(
        self,
        run_id: str,
        queue_seconds: float | None,
        slot: Slot | None = None,
    ) -> DockerStatsSampler:
        target_slot = slot or self.slot

        def _persist_sample(m: SampledRunMetrics) -> None:
            self.db.upsert_run_resources(
                run_id,
                slot_id=target_slot.slot_id,
                queue_seconds=queue_seconds,
                peak_ram_bytes=m.peak_ram_bytes,
                peak_cpu_percent=m.peak_cpu_percent,
                cpu_seconds=m.cpu_seconds,
                sample_count=m.sample_count,
                measurement_source=m.measurement_source,
                oom_killed=m.oom_killed,
            )
            self.db.record_sampled_peaks(
                run_id,
                sampled_peak_ram_bytes=m.peak_ram_bytes,
                containers=[
                    {
                        "container_id": c.container_id,
                        "name": c.name,
                        "image": c.image,
                        "peak_ram_bytes": c.peak_ram_bytes,
                        "peak_cpu_percent": c.peak_cpu_percent,
                    }
                    for c in m.containers.values()
                ],
            )

        return DockerStatsSampler(
            target_slot.docker_host,
            interval_seconds=self.settings.metrics_sample_interval_seconds,
            on_sample=_persist_sample,
        )

    async def execute_claimed_run(
        self,
        run_row: dict[str, Any],
        slot_state: SlotState | None = None,
        *,
        defer_callback: bool = False,
    ) -> None:
        run_id = run_row["id"]
        if slot_state is None:
            assigned_id = str(run_row.get("assigned_slot") or "slot-0")
            if assigned_id not in self._slots_by_id:
                raise RuntimeError(f"Unknown assigned slot: {assigned_id!r}")
            slot_state = self._slots_by_id[assigned_id]
        slot = slot_state.slot

        queue_seconds = compute_duration_seconds(
            run_row.get("created_at"), run_row.get("started_at")
        )
        existing_rr = self.db.get_run_resources(run_id) or {}
        req_ram_mb = (
            int(run_row["requested_ram_mb"])
            if run_row.get("requested_ram_mb") is not None
            else (
                int(existing_rr["requested_ram_mb"])
                if existing_rr.get("requested_ram_mb") is not None
                else self.settings.default_run_ram_mb
            )
        )
        req_cpus = (
            float(run_row["requested_cpus"])
            if run_row.get("requested_cpus") is not None
            else (
                float(existing_rr["requested_cpus"])
                if existing_rr.get("requested_cpus") is not None
                else self.settings.default_run_cpus
            )
        )

        self.db.upsert_run_resources(
            run_id,
            slot_id=slot.slot_id,
            queue_seconds=queue_seconds,
            measurement_source=MEASUREMENT_SOURCE_SAMPLED,
        )
        sampled_metrics = SampledRunMetrics()
        repo_row = self.db.get_repo_by_id(run_row["repo_id"])
        if not repo_row:
            finished_row = self.db.finish_run(
                run_id,
                status="failed",
                exit_code=1,
                error_message="Repository no longer exists",
            )
            run_seconds = (
                compute_duration_seconds(
                    finished_row.get("started_at"), finished_row.get("finished_at")
                )
                if finished_row
                else None
            )
            self.db.upsert_run_resources(
                run_id,
                slot_id=slot.slot_id,
                queue_seconds=queue_seconds,
                run_seconds=run_seconds,
                measurement_source=MEASUREMENT_SOURCE_SAMPLED,
            )
            self.db.release_run_reservation(run_id)
            if defer_callback:
                self.schedule_callback(run_row.get("callback_url"), run_id, "failed")
            else:
                await self._deliver_callback(run_row.get("callback_url"), run_id, "failed")
            return

        credential = self.secret_box.decrypt_str(repo_row.get("encrypted_credential") or "")
        credential_type = str(repo_row.get("credential_type") or "none")
        if credential_type == "global":
            # Use the account-wide Git credential configured once in Repos settings.
            global_row = self.db.get_global_git_credential()
            global_type = str(global_row.get("git_credential_type") or "none")
            global_value = self.secret_box.decrypt_str(
                global_row.get("encrypted_git_credential") or ""
            )
            credential = global_value
            credential_type = global_type if (global_value and global_type != "none") else "none"
        secrets_dict = self.secret_box.decrypt_dict(repo_row.get("encrypted_secrets") or "")
        mask_values = [
            credential,
            *secrets_dict.values(),
            *github_secret_values(self.db, self.secret_box),
        ]
        masker = SecretMasker(mask_values)
        # Pull request runs started by the GitHub integration. Fork PR code is untrusted: it
        # gets no secrets, no saved clone credential and no Docker access. A rerun of failed
        # jobs (ACT-37) is treated exactly like the run it reruns.
        pr_commit = github_store.pr_commit_for_run_or_original(self.db, run_id)
        untrusted = bool(pr_commit and pr_commit["is_fork"])
        if untrusted:
            credential, credential_type, secrets_dict = "", "none", {}
            repo_row = {**repo_row, "allow_dind": 0}
        default_branch_only = default_branch_only_keys(repo_row) & secrets_dict.keys()
        changed = bool(run_row.get("has_overlay") or run_row.get("has_replacement_workflow"))

        workspace_dir = slot.workspace_root / f"ws-{run_id}"
        run_tmp_dir = slot.temp_root / f"tmp-{run_id}"
        timeout_seconds = max(1, int(repo_row.get("timeout_seconds") or 1800))
        deadline = asyncio.get_running_loop().time() + timeout_seconds

        final_status = "failed"
        final_exit_code: int | None = 1
        final_error: str | None = None
        cgroup_peak_ram: int | None = None
        cgroup_cpu_seconds: float | None = None
        cgroup_oom_killed = False
        build_oom_kills = 0
        used_cgroup_v2 = False
        cleanup_ok = True
        act_finished = False  # only save cache entries if act ended by itself
        ctl = slot.cgroup_ctl if self.settings.budgets_enabled else None
        image_watcher: ImageUseWatcher | None = None

        try:
            # Never let this run use the previous run's refs or cache.
            slot_state.remote_refs, slot_state.cache = "", None
            slot.ensure_dirs()
            if workspace_dir.exists():
                self._rmtree_force(workspace_dir)
            if run_tmp_dir.exists():
                self._rmtree_force(run_tmp_dir)
            workspace_dir.mkdir(parents=True, mode=0o700)
            run_tmp_dir.mkdir(parents=True, mode=0o700)

            # Never start on a slot that could still hold another run's files.
            if not await self._cleanup_slot_daemon_containers(slot=slot, ignore_errors=False):
                raise RuntimeError(
                    "The slot's Docker could not be cleaned, so the run was not started"
                )
            # Jobs can reach only the private networks this run is allowed: see job_network.py.
            # Fork pull request code gets no exceptions at all, not even the server's (ACT-3).
            allowed_networks = [] if untrusted else self._job_allowed_networks(repo_row)
            has_firewall = await apply_allowed_networks(slot.docker_host, allowed_networks)
            if untrusted and not has_firewall:
                raise RuntimeError(
                    "Not running this fork pull request: the slot's Docker sidecar has no job "
                    "firewall (no egress folder next to its Docker socket), so its jobs could "
                    "reach private networks. Use the Compose files' sidecars."
                )
            if has_firewall and allowed_networks:
                self._append_system_step(
                    run_id,
                    step_id="network",
                    step_name="Network",
                    status="passed",
                    exit_code=0,
                    text=(
                        "Jobs may also reach these private networks: "
                        f"{', '.join(allowed_networks)}\n"
                    ),
                )

            # Step 1: Clone & checkout exact commit
            self._append_system_step(
                run_id,
                step_id="checkout",
                step_name="Clone repository",
                status="running",
                text=f"Cloning {masker.mask(repo_row['git_url'])} at ref '{masker.mask(run_row['requested_ref'])}'...\n",
            )
            commit_sha = await self._clone_and_checkout(
                run_id=run_id,
                git_url=repo_row["git_url"],
                requested_ref=run_row["requested_ref"],
                credential_type=credential_type,
                credential=credential,
                workspace_dir=workspace_dir,
                run_tmp_dir=run_tmp_dir,
                masker=masker,
                deadline=deadline,
                slot_state=slot_state,
                read_remote_refs=bool(default_branch_only) and not changed,
                fork_check_repo_id=None if pr_commit is not None else int(repo_row["id"]),
            )
            self.db.set_run_commit_sha(run_id, commit_sha)
            if (
                pr_commit is None
                and github_store.is_fork_head_sha(self.db, int(repo_row["id"]), commit_sha)
                and not is_branch_head(slot_state.remote_refs, commit_sha)
            ):
                # Asked for by hand (for example with a pull request ref): it isn't linked to
                # an approved commit, so it would run fork code with secrets (ACT-3). Once the
                # pull request is merged (fast-forward), the commit is the head of a branch of
                # this repository on the Git server, and then it's trusted code.
                raise _CloneFailed(
                    1,
                    f"Commit {commit_sha} is from a fork pull request. Fork pull request code "
                    "only runs after an admin approves the commit on the GitHub page.",
                )
            event_path: Path | None = None
            act_cwd: Path | None = None
            if pr_commit is not None:
                event_path, act_cwd = self._prepare_pr_checkout(
                    pr_commit=pr_commit,
                    repo_row=repo_row,
                    commit_sha=commit_sha,
                    untrusted=untrusted,
                    workspace_dir=workspace_dir,
                    run_tmp_dir=run_tmp_dir,
                )
            self._append_system_step(
                run_id,
                step_id="checkout",
                step_name="Clone repository",
                status="passed",
                exit_code=0,
                text=f"Checked out commit {commit_sha}\n"
                + (
                    "Untrusted fork pull request: no secrets, saved credentials, Docker access, "
                    "private network exceptions or dependency cache.\n"
                    if untrusted
                    else ""
                ),
            )
            run_secrets = choose_run_secrets(
                secrets_dict,
                default_branch_only,
                remote_refs=slot_state.remote_refs,
                commit_sha=commit_sha,
                changed=changed,
            )
            if run_secrets.withheld:
                self._append_system_step(
                    run_id,
                    step_id="secrets",
                    step_name="Secrets",
                    status="passed",
                    exit_code=0,
                    text=(
                        "Not giving this run the secrets marked default branch only ("
                        f"{', '.join(run_secrets.withheld)}), because {run_secrets.reason}.\n"
                    ),
                )

            if self._is_cancelled(run_id, slot_state):
                raise _RunCancelled()

            # Step 2: Apply overlay and/or replacement workflow
            workflow_arg = self._apply_overlay_and_workflow(
                run_row=run_row,
                workspace_dir=workspace_dir,
                run_tmp_dir=run_tmp_dir,
            )

            if not (self.settings.allow_dind_jobs and repo_row.get("allow_dind")):
                # Jobs without Docker access mustn't ask act for it (ACT-31): checked after
                # overlay files and a replacement workflow are written.
                try:
                    await asyncio.to_thread(
                        check_docker_off_workspace,
                        workspace_dir,
                        workflow_arg,
                        run_row.get("event_name") or "push",  # act's default event
                    )
                except DockerAccessRefused as exc:
                    raise _WorkflowRefused(str(exc)) from None

            # Whole-run cgroup v2 limits inside the sidecar, set before the runner image build so
            # the build runs within them and counts in the run's peak RAM, CPU time and OOM kills.
            if ctl is not None:
                await ctl.reset()
                await ctl.configure(ram_mb=req_ram_mb, cpus=req_cpus)

            # Build the repository's own runner image if it asks for one (ACT-41).
            try:
                built_image = await self._runner_image_for_run(
                    run_id=run_id,
                    repo_row=repo_row,
                    slot_state=slot_state,
                    workspace_dir=workspace_dir,
                    run_tmp_dir=run_tmp_dir,
                    masker=masker,
                    deadline=deadline,
                    untrusted=untrusted,
                    ram_mb=req_ram_mb,
                    cpus=req_cpus,
                )
            finally:
                if ctl is not None and runner_build.builds_runner_image(repo_row):
                    # Read now too, in case the run stops here (a build that fails the run).
                    build_stats = await self._read_cgroup_stats(ctl, run_id, slot)
                    if build_stats is not None:
                        cgroup_peak_ram = build_stats.memory_peak_bytes
                        cgroup_cpu_seconds = build_stats.cpu_seconds
                        build_oom_kills = build_stats.oom_kill_count
                        used_cgroup_v2 = True
            if built_image:
                repo_row = {**repo_row, "default_image": built_image}

            # Reuse a recent identical pass if the repository allows it (raises _ResultReused).
            reuse_args: dict[str, Any] = dict(
                run_row=run_row,
                repo_row=repo_row,
                slot=slot,
                commit_sha=commit_sha,
                secrets_dict=run_secrets.given,  # what it really gets (ACT-32)
                workflow_arg=workflow_arg,
                ram_mb=req_ram_mb,
                cpus=req_cpus,
                job_firewall=has_firewall,
                allowed_networks=allowed_networks,
                pr_commit=pr_commit,
                untrusted=untrusted,
                cache_plan=self._cache_plan(run_row, commit_sha, slot_state, untrusted),
            )
            store_key_after_pass = await self._check_for_reusable_result(
                workspace_dir=workspace_dir, **reuse_args
            )

            if not untrusted:  # fork pull request code never reads or saves the cache (ACT-3)
                slot_state.cache = await self._open_run_cache(
                    run_row=run_row, repo_row=repo_row, commit_sha=commit_sha, slot_state=slot_state
                )
            slot_state.artifact_url = await self._artifact_proxy_url(
                run_id, slot_state, untrusted=untrusted
            )
            if slot_state.cache is not None and has_firewall:
                await self._let_jobs_reach_the_cache(slot_state, allowed_networks)
            elif slot_state.artifact_url is not None and has_firewall:
                await self._let_jobs_reach_artifacts(slot_state, allowed_networks)
            if slot_state.cache is not None:
                # Hide the token everywhere, including in job and step names.
                masker = SecretMasker(
                    [*mask_values, slot_state.cache.run.token]
                )

            # Step 3: Run nektos/act against the slot's Docker daemon while sampling sidecar stats
            sampler_stop = asyncio.Event()
            sampler_task: asyncio.Task[SampledRunMetrics] | None = None
            sampler: DockerStatsSampler | None = None
            if self.settings.metrics_sample_interval_seconds > 0:
                sampler = self._create_stats_sampler(run_id, queue_seconds, slot=slot)
                sampler_task = asyncio.create_task(
                    sampler.run_until_stopped(sampler_stop),
                    name=f"act-ci-metrics-{run_id}",
                )
            image_watcher = ImageUseWatcher(slot.docker_host, since=time.time())
            image_watch_task = asyncio.create_task(
                image_watcher.watch(), name=f"act-ci-images-{run_id}"
            )
            try:
                act_rc = await self._invoke_act(
                    run_id=run_id,
                    repo_row=repo_row,
                    run_row=run_row,
                    secrets_dict=run_secrets.given,
                    workspace_dir=workspace_dir,
                    run_tmp_dir=run_tmp_dir,
                    workflow_arg=workflow_arg,
                    masker=masker,
                    deadline=deadline,
                    slot_state=slot_state,
                    event_path=event_path,
                    act_cwd=act_cwd,
                    untrusted=untrusted,
                )
            finally:
                # What it has seen so far stays in image_watcher.refs.
                image_watch_task.cancel()
                sampler_stop.set()
                if sampler_task is not None:
                    try:
                        await asyncio.wait_for(sampler_task, timeout=2.5)
                    except asyncio.TimeoutError:
                        sampler_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await sampler_task
                    except asyncio.CancelledError:
                        sampler_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await sampler_task
                        raise
                if sampler is not None:
                    sampled_metrics = sampler.metrics
                if ctl is not None:
                    cg_stats = await self._read_cgroup_stats(ctl, run_id, slot)
                    if cg_stats is not None:
                        # The cgroup wasn't reset after the build, so these include it.
                        cgroup_peak_ram = cg_stats.memory_peak_bytes
                        cgroup_cpu_seconds = cg_stats.cpu_seconds
                        # A build killed for memory already said so in its own step (and in
                        # fallback mode the jobs ran with the default image): only OOM kills
                        # after it fail the run here.
                        cgroup_oom_killed = cg_stats.oom_kill_count > build_oom_kills
                        used_cgroup_v2 = True

            if self._is_cancelled(run_id, slot_state):
                raise _RunCancelled()

            if cgroup_oom_killed:
                final_status = "failed"
                final_exit_code = 137
                final_error = f"Out of memory (exceeded {req_ram_mb} MB limit)"
                self._append_system_step(
                    run_id,
                    step_id="lifecycle",
                    step_name="Out of memory",
                    status="failed",
                    exit_code=137,
                    text=f"Run terminated by cgroup v2 OOM killer after exceeding {req_ram_mb} MB RAM limit.\n",
                )
            elif act_rc == 0:
                act_finished = True
                final_status = "passed"
                final_exit_code = 0
            else:
                # 1 means a job failed. Others may have passed, and their entries can be saved.
                act_finished = act_rc == 1
                final_status = "failed"
                final_exit_code = act_rc
                final_error = f"act exited with code {act_rc}"

            if final_status == "passed" and store_key_after_pass:
                # The runner image was pulled during this run, so its ID is known now.
                late_key, _ = await self._reuse_key_for_run(**reuse_args)
                if late_key:
                    self.db.set_run_reuse_key(run_id, late_key)

        except _ResultReused as reused:
            final_status = "passed"
            final_exit_code = 0
            final_error = None
            # Nothing ran, so record no measurement: a runner image build before the reuse
            # check would otherwise look like the whole run's peak RAM and CPU (ACT-41).
            cgroup_peak_ram = None
            cgroup_cpu_seconds = None
            cgroup_oom_killed = False
            used_cgroup_v2 = False
            self.db.set_run_reused_from(run_id, reused.original_run_id)
            self._append_system_step(
                run_id,
                step_id="reuse",
                step_name="Reuse a recent passing result",
                status="passed",
                exit_code=0,
                text=(
                    f"Run {reused.original_run_id} passed at {reused.finished_at} with the same "
                    "commit, workflow, settings, secrets, runner image and act version, so its "
                    "result was reused and nothing was run. Use Run again to run it anyway.\n"
                ),
            )
        except _RunCancelled:
            final_status = "cancelled"
            final_exit_code = -1
            fresh_row = self.db.get_run(run_id)
            replaced_by = (
                fresh_row.get("replaced_by_run_id") if fresh_row else None
            )
            if replaced_by:
                final_error = f"Replaced by {replaced_by}"
                cancel_text = f"Replaced by {replaced_by}; stopping containers.\n"
            else:
                final_error = "Run cancelled"
                cancel_text = "Cancellation requested; stopping containers.\n"
            self._append_system_step(
                run_id,
                step_id="lifecycle",
                step_name="Run cancelled",
                status="cancelled",
                text=cancel_text,
            )
        except _RunTimedOut:
            final_status = "timed_out"
            final_exit_code = -1
            final_error = f"Run exceeded timeout of {timeout_seconds}s"
            self._append_system_step(
                run_id,
                step_id="lifecycle",
                step_name="Run timed out",
                status="cancelled",
                text=f"Run killed after exceeding timeout ({timeout_seconds}s).\n",
            )
        except _WorkflowRefused as exc:
            final_status = "failed"
            final_exit_code = 1
            final_error = masker.mask(f"Not running this workflow: {exc}")
            self._append_system_step(
                run_id,
                step_id="workflow-check",
                step_name="Workflow check",
                status="failed",
                exit_code=1,
                text=masker.mask(
                    f"Not running this workflow: {exc}\n"
                    "This repository isn't allowed to use Docker inside workflow jobs, so "
                    "workflows can't ask for more access. See \"What jobs can reach on the "
                    "network\" in the README.\n"
                ),
            )
        except _RunnerBuildFailed as exc:
            # The build step already says why (ACT-41). act never ran, so an out-of-memory
            # kill during the build is the run's.
            final_status = "failed"
            final_exit_code = 1
            final_error = masker.mask(str(exc))
            cgroup_oom_killed = cgroup_oom_killed or build_oom_kills > 0
        except _ArtifactUploadsStopped as exc:
            # The "Artifact upload limit" step already says why.
            final_status = "failed"
            final_exit_code = 1
            final_error = masker.mask(str(exc))
        except _CloneFailed as exc:
            final_status = "failed"
            final_exit_code = exc.exit_code
            final_error = masker.mask(str(exc))
            self._append_system_step(
                run_id,
                step_id="checkout",
                step_name="Clone repository",
                status="failed",
                exit_code=exc.exit_code,
                text=masker.mask(f"{exc}\n"),
            )
        except Exception as exc:
            final_status = "failed"
            final_exit_code = 1
            final_error = masker.mask(str(exc))
            self._append_system_step(
                run_id,
                step_id="lifecycle",
                step_name="Runner error",
                status="failed",
                exit_code=1,
                text=masker.mask(f"Runner error: {exc}\n"),
            )
        finally:
            # Always clean temporary credentials/secrets, workspace, slot containers, and reset cgroups!
            # act has stopped by now, so its uploads are complete: keep them first (ACT-36).
            await self._keep_run_artifacts(run_id, run_tmp_dir, untrusted=untrusted)
            self._rmtree_force(run_tmp_dir)
            self._rmtree_force(workspace_dir)
            cache, slot_state.cache = slot_state.cache, None
            slot_state.remote_refs = ""
            slot_state.artifact_url = None
            relay = self._artifact_relays.get(slot.slot_id)
            if relay is not None:
                # Until the next run sets its own allowance, nothing gets through.
                relay.limit_uploads(0)
                relay.block()
            try:
                if cache is not None:
                    await asyncio.to_thread(self._close_run_cache, cache, save=act_finished)
            finally:
                try:
                    if image_watcher is not None:
                        await self._record_image_use(slot, image_watcher.refs)
                finally:
                    cleanup_ok = await self._cleanup_and_reset_slot(slot_state)

        finished_row = self.db.finish_run(
            run_id,
            status=final_status,
            exit_code=final_exit_code,
            error_message=masker.mask(final_error) if final_error else None,
        )
        run_seconds = (
            compute_duration_seconds(
                finished_row.get("started_at"), finished_row.get("finished_at")
            )
            if finished_row
            else None
        )
        self.db.upsert_run_resources(
            run_id,
            slot_id=slot.slot_id,
            queue_seconds=queue_seconds,
            run_seconds=run_seconds,
            peak_ram_bytes=(
                cgroup_peak_ram if used_cgroup_v2 else sampled_metrics.peak_ram_bytes
            ),
            peak_cpu_percent=sampled_metrics.peak_cpu_percent,
            cpu_seconds=(
                cgroup_cpu_seconds if used_cgroup_v2 else sampled_metrics.cpu_seconds
            ),
            sample_count=sampled_metrics.sample_count,
            measurement_source=(
                MEASUREMENT_SOURCE_CGROUP_V2
                if used_cgroup_v2
                else sampled_metrics.measurement_source
            ),
            oom_killed=cgroup_oom_killed or sampled_metrics.oom_killed,
        )

        # Hold the slot and reservation until cleanup succeeds; if cleanup failed, keep
        # the reservation active and take the slot out of rotation until it recovers.
        if cleanup_ok:
            self.db.release_run_reservation(run_id)
        else:
            slot_state.healthy = False
            slot_state.unhealthy_reason = (
                f"Cleanup failed after {run_id}; holding reservation until slot recovers"
            )
            slot_state.stuck_run_id = run_id
            logger.error(
                "Cleanup failed for %s on %s; keeping reservation active and marking slot unhealthy",
                run_id,
                slot.slot_id,
            )

        if defer_callback:
            self.schedule_callback(
                run_row.get("callback_url"), run_id, final_status
            )
        else:
            await self._deliver_callback(
                run_row.get("callback_url"), run_id, final_status
            )

    def _job_allowed_networks(self, repo_row: dict[str, Any]) -> list[str]:
        """The server's allowed networks plus the repository's own."""
        return parse_networks(
            [
                *self.settings.job_allowed_networks,
                *str(repo_row.get("job_allowed_networks") or "").split(),
            ],
            limit=2 * MAX_NETWORKS,
        )

    def _prepare_pr_checkout(
        self,
        *,
        pr_commit: dict[str, Any],
        repo_row: dict[str, Any],
        commit_sha: str,
        untrusted: bool,
        workspace_dir: Path,
        run_tmp_dir: Path,
    ) -> tuple[Path, Path | None]:
        """Check a PR checkout and write act's event file. Returns (event file, act's cwd)."""
        expected = str(pr_commit["head_sha"]).lower()
        if commit_sha.strip().lower() != expected:
            raise _CloneFailed(
                1,
                f"Checked out {commit_sha} but the pull request commit is {expected}; "
                "not running a different commit",
            )
        act_cwd: Path | None = None
        if untrusted:
            try:
                prepare_untrusted_workspace(workspace_dir)
            except UntrustedCodeRefused as exc:
                raise _CloneFailed(1, f"Not running this fork pull request: {exc}") from None
            # act reads .actrc from its working folder, so it runs from an empty one.
            act_cwd = run_tmp_dir / "act-cwd"
            act_cwd.mkdir(mode=0o700, exist_ok=True)
        event_path = run_tmp_dir / "pr-event.json"
        event_path.write_text(
            json.dumps(build_pr_event(pr_commit, parse_github_repo(repo_row.get("git_url")))),
            encoding="utf-8",
        )
        return event_path, act_cwd

    def _is_cancelled(
        self, run_id: str, slot_state: SlotState | None = None
    ) -> bool:
        if slot_state is not None and slot_state.cancel_event.is_set():
            return True
        for st in self.slots:
            if st.active_run_id == run_id and st.cancel_event.is_set():
                return True
        fresh = self.db.get_run(run_id)
        return bool(fresh and fresh.get("cancel_requested"))

    def _append_system_step(
        self,
        run_id: str,
        *,
        step_id: str,
        step_name: str,
        status: str,
        exit_code: int | None = None,
        text: str = "",
    ) -> None:
        self.db.upsert_step_log(
            run_id,
            job_id="__system__",
            job_name="System",
            step_id=step_id,
            step_name=step_name,
            stage="Pre",
            status=status,
            exit_code=exit_code,
            append_text=text,
            timestamp=utc_now_iso(),
        )

    async def _clone_and_checkout(
        self,
        *,
        run_id: str,
        git_url: str,
        requested_ref: str,
        credential_type: str,
        credential: str,
        workspace_dir: Path,
        run_tmp_dir: Path,
        masker: SecretMasker,
        deadline: float,
        slot_state: SlotState | None = None,
        read_remote_refs: bool = False,
        fork_check_repo_id: int | None = None,
    ) -> str:
        git_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(run_tmp_dir),
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C.UTF-8",
        }

        if credential_type == "token" and credential:
            cred_file = run_tmp_dir / "git-token"
            cred_file.write_text(credential, encoding="utf-8")
            cred_file.chmod(0o600)
            askpass_script = run_tmp_dir / "git-askpass.sh"
            askpass_script.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                '  *Username*|*username*) printf "%s\\n" "x-access-token" ;;\n'
                f'  *) cat {shlex.quote(str(cred_file))} ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            askpass_script.chmod(0o700)
            git_env["GIT_ASKPASS"] = str(askpass_script)
        elif credential_type == "deploy_key" and credential:
            key_file = run_tmp_dir / "deploy_key"
            key_text = credential if credential.endswith("\n") else credential + "\n"
            key_file.write_text(key_text, encoding="utf-8")
            key_file.chmod(0o600)
            git_env["GIT_SSH_COMMAND"] = (
                f"ssh -i {shlex.quote(str(key_file))} "
                "-o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
            )

        git = self.settings.git_binary

        await self._exec_git(
            [git, "init", "--quiet"], workspace_dir, git_env, masker, deadline, run_id, slot_state
        )
        await self._exec_git(
            [git, "remote", "add", "origin", git_url],
            workspace_dir,
            git_env,
            masker,
            deadline,
            run_id,
            slot_state,
        )

        if requested_ref == "HEAD":
            await self._exec_git(
                [git, "fetch", "--depth=1", "origin", "HEAD"],
                workspace_dir,
                git_env,
                masker,
                deadline,
                run_id,
                slot_state,
            )
            await self._exec_git(
                [git, "checkout", "--detach", "FETCH_HEAD"],
                workspace_dir,
                git_env,
                masker,
                deadline,
                run_id,
                slot_state,
            )
        else:
            # For local directory paths (e.g. fixture repos), full fetch ensures non-tip
            # commit SHAs work across all git uploadpack.allowReachableSHA1InWant defaults.
            is_local_repo = git_url.startswith("/") or git_url.startswith("file://")
            rc = 1
            out = ""
            if not is_local_repo:
                rc, out = await self._exec_git_allow_fail(
                    [git, "fetch", "--depth=1", "origin", requested_ref],
                    workspace_dir,
                    git_env,
                    deadline,
                    run_id,
                    slot_state,
                )
            if rc == 0:
                await self._exec_git(
                    [git, "checkout", "--detach", "FETCH_HEAD"],
                    workspace_dir,
                    git_env,
                    masker,
                    deadline,
                    run_id,
                    slot_state,
                )
            else:
                await self._exec_git(
                    [git, "fetch", "--tags", "origin"],
                    workspace_dir,
                    git_env,
                    masker,
                    deadline,
                    run_id,
                    slot_state,
                )
                # Try requested_ref directly (commit SHA or tag) or origin/<branch>
                rc_co, out_co = await self._exec_git_allow_fail(
                    [git, "checkout", "--detach", requested_ref],
                    workspace_dir,
                    git_env,
                    deadline,
                    run_id,
                    slot_state,
                )
                if rc_co != 0:
                    rc_br, out_br = await self._exec_git_allow_fail(
                        [git, "checkout", "--detach", f"origin/{requested_ref}"],
                        workspace_dir,
                        git_env,
                        deadline,
                        run_id,
                        slot_state,
                    )
                    if rc_br != 0:
                        # Last resort: direct fetch of exact SHA with allowanysha1
                        rc_sha, out_sha = await self._exec_git_allow_fail(
                            [git, "fetch", "origin", requested_ref],
                            workspace_dir,
                            git_env,
                            deadline,
                            run_id,
                            slot_state,
                        )
                        if rc_sha == 0:
                            await self._exec_git(
                                [git, "checkout", "--detach", "FETCH_HEAD"],
                                workspace_dir,
                                git_env,
                                masker,
                                deadline,
                                run_id,
                                slot_state,
                            )
                        else:
                            raise _CloneFailed(
                                rc_co,
                                masker.mask(
                                    f"Failed to checkout ref '{requested_ref}': {out_co.strip() or out.strip()}"
                                ),
                            )

        sha_out = await self._exec_git(
            [git, "rev-parse", "HEAD"],
            workspace_dir,
            git_env,
            masker,
            deadline,
            run_id,
            slot_state,
        )
        commit_sha = sha_out.strip()
        # Attach a local branch so nektos/act can always resolve GITHUB_REF (even when
        # requested_ref was a raw commit SHA rather than a branch/tag name).
        branch_name = (
            requested_ref
            if re.match(r"^[A-Za-z0-9._-]+$", requested_ref)
            and requested_ref not in ("HEAD", commit_sha)  # Git doesn't allow a branch named HEAD
            else "act-ci"
        )
        await self._exec_git(
            [git, "checkout", "-B", branch_name, commit_sha],
            workspace_dir,
            git_env,
            masker,
            deadline,
            run_id,
            slot_state,
        )
        if fork_check_repo_id is not None and github_store.is_fork_head_sha(
            self.db, fork_check_repo_id, commit_sha
        ):
            read_remote_refs = True  # to see if a branch of this repository has it (ACT-3)
        if slot_state is not None and (read_remote_refs or self.dep_cache.enabled):
            # Read after checkout, so a push in between can only make the checks stricter. If
            # this fails, the run just doesn't get the secrets that need it, or the cache.
            refs_rc, refs_out = await self._exec_git_allow_fail(
                [git, "ls-remote", "origin", "HEAD", "refs/heads/*", "refs/tags/*"],
                workspace_dir,
                git_env,
                deadline,
                run_id,
                slot_state,
            )
            slot_state.remote_refs = refs_out if refs_rc == 0 else ""
        # Wipe credentials from run_tmp_dir immediately after git clone completes!
        for p in run_tmp_dir.iterdir():
            if p.is_file():
                p.unlink(missing_ok=True)
        return commit_sha

    async def _exec_git_allow_fail(
        self,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        deadline: float,
        run_id: str,
        slot_state: SlotState | None = None,
    ) -> tuple[int, str]:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise _RunTimedOut()
        if self._is_cancelled(run_id, slot_state):
            raise _RunCancelled()

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        comm_task = asyncio.create_task(proc.communicate())
        try:
            while not comm_task.done():
                if self._is_cancelled(run_id, slot_state):
                    await self._terminate_process_group(proc)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(comm_task, timeout=1.0)
                    raise _RunCancelled()
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    await self._terminate_process_group(proc)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(comm_task, timeout=1.0)
                    raise _RunTimedOut()
                slice_s = min(0.25, remaining)
                done, _ = await asyncio.wait({comm_task}, timeout=slice_s)
                if done:
                    break
            stdout_bytes, _ = await comm_task
            return int(proc.returncode or 0), stdout_bytes.decode("utf-8", errors="replace")
        except asyncio.CancelledError:
            await self._terminate_process_group(proc)
            if not comm_task.done():
                comm_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await comm_task
            raise
        finally:
            if not comm_task.done():
                comm_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await comm_task

    async def _exec_git(
        self,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        masker: SecretMasker,
        deadline: float,
        run_id: str,
        slot_state: SlotState | None = None,
    ) -> str:
        rc, out = await self._exec_git_allow_fail(
            cmd, cwd, env, deadline, run_id, slot_state
        )
        if rc != 0:
            raise _CloneFailed(rc, masker.mask(out.strip() or f"git exited with {rc}"))
        return out

    def _apply_overlay_and_workflow(
        self,
        *,
        run_row: dict[str, Any],
        workspace_dir: Path,
        run_tmp_dir: Path,
    ) -> str | None:
        """Apply overlay files onto workspace and prepare -W workflow argument if needed."""
        ws_real = workspace_dir.resolve()
        payload: dict[str, Any] = {}
        if run_row.get("encrypted_payload"):
            payload = json.loads(
                self.secret_box.decrypt_str(run_row["encrypted_payload"])
            )

        overlay = payload.get("overlay")
        if isinstance(overlay, dict):
            for rel_path, content in overlay.items():
                norm_rel = validate_relative_workspace_path(str(rel_path))
                # Reject symlinks anywhere along parent chain inside the cloned repo
                current = workspace_dir
                for part in norm_rel.split("/")[:-1]:
                    current = current / part
                    if current.is_symlink():
                        raise RuntimeError(
                            f"Refusing to write overlay through symlink: {norm_rel}"
                        )
                target = workspace_dir / norm_rel
                if target.is_symlink():
                    target.unlink()
                target.parent.mkdir(parents=True, exist_ok=True)
                resolved_parent = target.parent.resolve()
                if resolved_parent != ws_real and ws_real not in resolved_parent.parents:
                    raise RuntimeError(f"Overlay path escaped workspace: {norm_rel}")
                target.write_text(str(content), encoding="utf-8")

        replacement_wf = payload.get("replacement_workflow")
        if replacement_wf:
            # Write replacement workflow into .github/workflows override and mark git-ignored
            dot_github = workspace_dir / ".github"
            wf_dir = dot_github / "workflows"
            if dot_github.is_symlink() or wf_dir.is_symlink():
                raise RuntimeError("Refusing to write workflow into symlinked .github/workflows")
            wf_dir.mkdir(parents=True, exist_ok=True)
            override_rel = ".github/workflows/__act_ci_replacement__.yml"
            override_path = workspace_dir / override_rel
            if override_path.is_symlink():
                override_path.unlink()
            override_path.write_text(str(replacement_wf), encoding="utf-8")

            git_exclude = workspace_dir / ".git" / "info" / "exclude"
            if git_exclude.parent.is_dir() and not git_exclude.is_symlink():
                existing_excl = (
                    git_exclude.read_text(encoding="utf-8")
                    if git_exclude.exists()
                    else ""
                )
                marker_line = f"/{override_rel}"
                if marker_line not in existing_excl.splitlines():
                    prefix = (
                        ""
                        if (not existing_excl or existing_excl.endswith("\n"))
                        else "\n"
                    )
                    git_exclude.write_text(
                        f"{existing_excl}{prefix}{marker_line}\n",
                        encoding="utf-8",
                    )
            return override_rel

        if run_row.get("workflow_path"):
            norm_wf = validate_relative_workspace_path(str(run_row["workflow_path"]))
            wf_target = (workspace_dir / norm_wf).resolve()
            if wf_target != ws_real and ws_real not in wf_target.parents:
                raise RuntimeError(f"Workflow path escaped workspace: {norm_wf}")
            return norm_wf

        return None

    @staticmethod
    def _detect_local_container_ip() -> str | None:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        return None

    def build_act_command(
        self,
        *,
        default_image: str,
        event_name: str | None,
        workflow_arg: str | None,
        workspace_dir: Path,
        secret_file: Path,
        allow_dind: bool = False,
        artifact_dir: Path | None = None,
        artifact_addr: str | None = None,
        artifact_port: int | None = None,
        slot: Slot | None = None,
        job: str | None = None,
        event_path: Path | None = None,
        cache_url: str | None = None,
    ) -> list[str]:
        """Build nektos/act v0.2.98 invocation using verified flags only (copy mode, JSON output)."""
        target_slot = slot or self.slot
        daemon_sock = target_slot.docker_host if allow_dind else "-"
        cmd: list[str] = [self.settings.act_binary]
        if event_name:
            cmd.append(event_name)
        cmd.extend(
            [
                "-C",
                str(workspace_dir),
                "--json",
                "--rm",
                "--pull=false",
                "--concurrent-jobs",
                str(max(1, self.settings.concurrent_jobs)),
                "--no-cache-server",  # Act-CI runs its own: see cache_server.py
                "--action-cache-path",
                str(target_slot.cache_dir / "actions"),
                "--container-daemon-socket",
                daemon_sock,
                "--secret-file",
                str(secret_file),
            ]
        )
        if cache_url is not None:
            cmd.extend(["--env", f"ACTIONS_CACHE_URL={cache_url}"])
        if not allow_dind:
            # Raw sockets could send packets the job firewall doesn't expect (ACT-30). Jobs
            # allowed Docker can turn the firewall off anyway, and may need ping.
            cmd.extend(["--container-cap-drop", "NET_RAW"])
            # act restricts workflow container options and host folder volumes itself when
            # it has no Docker socket ("auto"); say so explicitly, so nothing can turn it off.
            cmd.extend(["--container-options-policy", "restrict"])
        if allow_dind:
            cmd.extend(
                [
                    "--container-options",
                    "-v /tmp:/tmp -v /home/runner/work/_temp:/home/runner/work/_temp --network=host",
                ]
            )
        if artifact_dir is not None:
            cmd.extend(["--artifact-server-path", str(artifact_dir)])
            if artifact_addr:
                cmd.extend(["--artifact-server-addr", artifact_addr])
            port = (
                artifact_port
                if artifact_port is not None
                else artifact_server_port(target_slot.slot_index)
            )
            cmd.extend(["--artifact-server-port", str(port)])
        for label in ACT_PLATFORM_LABELS:
            cmd.extend(["-P", f"{label}={default_image}"])
        if event_path is not None:
            cmd.extend(["--eventpath", str(event_path)])
        if workflow_arg:
            cmd.extend(["-W", workflow_arg])
        # Checked again here: the job ID becomes an act argument.
        safe_job = validate_job_id(job)
        if safe_job:
            cmd.extend(["-j", safe_job])
        return cmd

    async def _invoke_act(
        self,
        *,
        run_id: str,
        repo_row: dict[str, Any],
        run_row: dict[str, Any],
        secrets_dict: dict[str, str],
        workspace_dir: Path,
        run_tmp_dir: Path,
        workflow_arg: str | None,
        masker: SecretMasker,
        deadline: float,
        slot_state: SlotState | None = None,
        event_path: Path | None = None,
        act_cwd: Path | None = None,
        untrusted: bool = False,
    ) -> int:
        target_state = slot_state or self.slots[0]
        target_slot = target_state.slot
        secret_file = run_tmp_dir / "act.secrets"
        lines = [
            f"{k}={_escape_secret_file_value(v)}"
            for k, v in sorted(secrets_dict.items())
        ]
        fd = os.open(str(secret_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8"))
        finally:
            os.close(fd)

        allow_dind = bool(self.settings.allow_dind_jobs and repo_row.get("allow_dind"))
        # Fork pull request runs keep nothing, so act gets no artifact server for them unless
        # ACT_CI_ARTIFACT_SERVER=1 asks for one.
        enable_art = artifact_server_enabled(self.settings, untrusted=untrusted)
        artifact_dir: Path | None = None
        artifact_addr: str | None = None
        runtime_url: str | None = None
        if enable_art:
            artifact_dir = run_tmp_dir / "artifacts"
            artifact_dir.mkdir(parents=True, exist_ok=True)
            artifact_addr = self._detect_local_container_ip() if allow_dind else None
            if target_state.artifact_url:
                # Jobs come through the slot's artifact proxy and relay (ACT-36): act listens on
                # loopback only, and tells jobs the proxy's address instead of its own.
                artifact_addr = "127.0.0.1"
                runtime_url = f"{target_state.artifact_url}/"
            elif self.settings.cache_dir is not None:
                # Compose without the slot's proxy: jobs can't reach act's server at all, so
                # it stays on loopback too instead of listening on web's own network.
                artifact_addr = "127.0.0.1"

        cmd = self.build_act_command(
            default_image=repo_row["default_image"],
            event_name=run_row.get("event_name"),
            workflow_arg=workflow_arg,
            workspace_dir=workspace_dir,
            secret_file=secret_file,
            allow_dind=allow_dind,
            artifact_dir=artifact_dir,
            artifact_addr=artifact_addr,
            slot=target_slot,
            job=run_row.get("job_filter"),
            event_path=event_path,
            cache_url=target_state.cache.url if target_state.cache is not None else None,
        )

        act_home = run_tmp_dir / "act-home"
        act_home.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(act_home),
            "XDG_CACHE_HOME": str(target_slot.cache_dir),
            "XDG_CONFIG_HOME": str(act_home / ".config"),
            "DOCKER_HOST": target_slot.docker_host,
            "LC_ALL": "C.UTF-8",
        }
        if not allow_dind:
            env["ACT_CONTAINER_DAEMON_SOCKET"] = "-"
        if runtime_url is not None:
            env["ACTIONS_RUNTIME_URL"] = runtime_url  # act gives jobs this, and RESULTS_URL

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(act_cwd or workspace_dir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )

        async def _stream_stdout() -> None:
            assert proc.stdout is not None
            loop = asyncio.get_running_loop()
            pending_key: tuple[str, str, str] | None = None
            pending_meta: dict[str, Any] = {}
            pending_chunks: list[str] = []
            last_flush = loop.time()

            flush_timer: asyncio.TimerHandle | None = None

            def _cancel_flush_timer() -> None:
                nonlocal flush_timer
                if flush_timer is not None:
                    flush_timer.cancel()
                    flush_timer = None

            def _flush_pending() -> None:
                nonlocal pending_key, pending_meta, pending_chunks, last_flush
                _cancel_flush_timer()
                if pending_key is None or not pending_chunks:
                    pending_key = None
                    pending_chunks = []
                    return
                self.db.upsert_step_log(
                    run_id,
                    job_id=pending_meta["job_id"],
                    job_name=pending_meta["job_name"],
                    step_id=pending_meta["step_id"],
                    step_name=pending_meta["step_name"],
                    stage=pending_meta["stage"],
                    status=None,
                    exit_code=None,
                    append_text="".join(pending_chunks),
                    timestamp=pending_meta.get("timestamp"),
                )
                pending_key = None
                pending_chunks = []
                last_flush = loop.time()

            def _schedule_flush() -> None:
                nonlocal flush_timer
                if flush_timer is None:
                    flush_timer = loop.call_later(0.1, _flush_pending)

            try:
                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    decoded = raw_line.decode("utf-8", errors="replace")
                    parsed = parse_act_json_line(decoded)
                    if parsed is not None:
                        mapped = map_act_json_event(parsed)
                        if mapped["append_text"] or mapped["status"]:
                            job_name_m = masker.mask(mapped["job_name"])
                            step_name_m = masker.mask(mapped["step_name"])
                            text_m = masker.mask(mapped["append_text"])
                            key = (mapped["job_id"], mapped["step_id"], mapped["stage"])
                            if mapped["status"] is not None:
                                if pending_key == key and pending_chunks:
                                    _cancel_flush_timer()
                                    text_m = "".join(pending_chunks) + text_m
                                    pending_key = None
                                    pending_chunks = []
                                else:
                                    _flush_pending()
                                self.db.upsert_step_log(
                                    run_id,
                                    job_id=mapped["job_id"],
                                    job_name=job_name_m,
                                    step_id=mapped["step_id"],
                                    step_name=step_name_m,
                                    stage=mapped["stage"],
                                    status=mapped["status"],
                                    exit_code=mapped["exit_code"],
                                    append_text=text_m,
                                    timestamp=mapped["timestamp"],
                                )
                                last_flush = loop.time()
                            elif text_m:
                                if pending_key is not None and pending_key != key:
                                    _flush_pending()
                                if pending_key is None:
                                    pending_key = key
                                    pending_meta = {
                                        "job_id": mapped["job_id"],
                                        "job_name": job_name_m,
                                        "step_id": mapped["step_id"],
                                        "step_name": step_name_m,
                                        "stage": mapped["stage"],
                                        "timestamp": mapped["timestamp"],
                                    }
                                else:
                                    pending_meta["job_name"] = job_name_m
                                    pending_meta["step_name"] = step_name_m
                                pending_chunks.append(text_m)
                                if (
                                    len(pending_chunks) >= 64
                                    or (loop.time() - last_flush) >= 0.1
                                ):
                                    _flush_pending()
                                else:
                                    _schedule_flush()
                    else:
                        clean_line = masker.mask(decoded)
                        if clean_line.strip():
                            key = ("__act__", "output", "Main")
                            if pending_key is not None and pending_key != key:
                                _flush_pending()
                            if pending_key is None:
                                pending_key = key
                                pending_meta = {
                                    "job_id": "__act__",
                                    "job_name": "Runner",
                                    "step_id": "output",
                                    "step_name": "act output",
                                    "stage": "Main",
                                    "timestamp": None,
                                }
                            pending_chunks.append(
                                clean_line
                                if clean_line.endswith("\n")
                                else f"{clean_line}\n"
                            )
                            if (
                                len(pending_chunks) >= 64
                                or (loop.time() - last_flush) >= 0.1
                            ):
                                _flush_pending()
                            else:
                                _schedule_flush()
            finally:
                _cancel_flush_timer()
                _flush_pending()

        reader_task = asyncio.create_task(_stream_stdout())
        timed_out = False
        cancelled = False
        uploads_stopped: list[str] = []
        upload_watch = self._start_artifact_upload_limit(
            run_id, target_state, artifact_dir, uploads_stopped
        )

        try:
            while proc.returncode is None:
                if self._is_cancelled(run_id, target_state):
                    cancelled = True
                    break
                if uploads_stopped:
                    break
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    timed_out = True
                    break
                wait_slice = min(0.25, remaining)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=wait_slice)
                except asyncio.TimeoutError:
                    continue

            if cancelled or timed_out or uploads_stopped:
                await self._terminate_process_group(proc)
                if target_slot.cgroup_ctl is not None and self.settings.budgets_enabled:
                    with contextlib.suppress(CgroupCtlError):
                        await target_slot.cgroup_ctl.kill()
                await self._cleanup_slot_daemon_containers(
                    slot=target_slot, ignore_errors=True
                )
        finally:
            if upload_watch is not None:
                upload_watch.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await upload_watch
            with contextlib.suppress(Exception):
                await asyncio.wait_for(reader_task, timeout=3.0)
            if not reader_task.done():
                reader_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader_task

        if cancelled:
            raise _RunCancelled()
        if timed_out:
            raise _RunTimedOut()
        if uploads_stopped:
            raise _ArtifactUploadsStopped(f"{uploads_stopped[0]} The run was stopped.")
        return int(proc.returncode or 0)

    # ---- Upload limit for act's artifact server (review 4 A4) ----

    def _start_artifact_upload_limit(
        self,
        run_id: str,
        slot_state: SlotState,
        artifact_dir: Path | None,
        uploads_stopped: list[str],
    ) -> asyncio.Task[None] | None:
        """Keep jobs from uploading more than the run may keep, while act runs.

        act's artifact server has no limit and writes into the data folder, next to the
        database. Two guards:

        - Through the slot's relay (Compose), the relay counts the bytes jobs send and closes
          their connections past the allowance, so the upload fails and the run goes on.
        - A watcher measures act's folder every few seconds. Past the allowance, with too many
          files, or with the disk nearly full, it closes the relay; when jobs reach act directly
          (no relay), it stops act instead, and the run fails.
        """
        if artifact_dir is None or not self.artifacts.enabled:
            return None  # ACT_CI_ARTIFACT_SERVER=1 without keeping: as before, no limit
        allowance = upload_allowance(self.artifacts.run_max_bytes)
        relay = (
            self._artifact_relays.get(slot_state.slot.slot_id)
            if slot_state.artifact_url
            else None
        )
        limit_mb = self.settings.artifacts_run_max_mb
        over_limit = (
            f"Jobs uploaded more artifact data than this run may keep ({limit_mb} MB, "
            "ACT_CI_ARTIFACTS_RUN_MAX_MB)."
        )
        noted: list[str] = []

        def note(reason: str) -> None:
            if noted:
                return
            noted.append(reason)
            then = (
                "Uploads that are still running fail, and further uploads in this run are "
                "refused." if relay is not None else "act is stopped, so the run fails."
            )
            self._append_system_step(
                run_id,
                step_id="artifacts-limit",
                step_name="Artifact upload limit",
                status="failed",
                exit_code=None,
                text=f"{reason} {then}\n",
            )

        if relay is not None:
            relay.limit_uploads(allowance, on_exceeded=lambda: note(over_limit))
        return asyncio.create_task(
            self._watch_artifact_uploads(
                artifact_dir, allowance, over_limit, relay, note, uploads_stopped
            ),
            name=f"act-ci-artifact-limit-{run_id}",
        )

    async def _watch_artifact_uploads(
        self,
        artifact_dir: Path,
        allowance: int,
        over_limit: str,
        relay: ArtifactRelay | None,
        note: Any,
        uploads_stopped: list[str],
    ) -> None:
        while True:
            await asyncio.sleep(ARTIFACT_WATCH_SECONDS)
            try:
                use = await asyncio.to_thread(folder_use, artifact_dir)
                free = (await asyncio.to_thread(shutil.disk_usage, artifact_dir)).free
            except OSError:
                continue
            reason = None
            if use.bytes > allowance:
                reason = over_limit
            elif use.too_many:
                reason = "Jobs uploaded more artifact files than Act-CI looks at in one run."
            elif use.bytes > 0 and free < MIN_FREE_BYTES:
                reason = (
                    "The disk with Act-CI's data folder is nearly full, so artifact uploads "
                    "were stopped."
                )
            if reason is None:
                continue
            note(reason)
            if relay is not None:
                relay.block()
            else:
                uploads_stopped.append(reason)
            return

    async def _terminate_process_group(
        self, proc: asyncio.subprocess.Process
    ) -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()

        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
            return
        except asyncio.TimeoutError:
            pass

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def _cleanup_slot_daemon_containers(
        self,
        slot: Slot | None = None,
        *,
        ignore_errors: bool = True,
    ) -> bool:
        """Remove ALL containers, custom networks and volumes on one slot daemon.

        Volumes can carry files from one run to the next. act mounts a writable one, named
        act-toolcache, in every job, so any left behind could change later runs.
        """
        target_slot = slot or self.slot
        docker = self.settings.docker_binary
        if not shutil.which(docker):
            return True
        rc, out = await self._run_short_cmd(
            [docker, "-H", target_slot.docker_host, "ps", "-aq"],
            timeout=15.0,
        )
        if rc != 0:
            return ignore_errors
        container_ids = _matching_lines(_CONTAINER_ID_RE, out)
        if container_ids:
            rm_rc, _ = await self._run_short_cmd(
                [docker, "-H", target_slot.docker_host, "rm", "-f", "-v", *container_ids],
                timeout=30.0,
            )
            if rm_rc != 0 and not ignore_errors:
                return False
            verify_rc, verify_out = await self._run_short_cmd(
                [docker, "-H", target_slot.docker_host, "ps", "-aq"],
                timeout=15.0,
            )
            left = _matching_lines(_CONTAINER_ID_RE, verify_out)
            if (verify_rc != 0 or left) and not ignore_errors:
                return False
        await self._run_short_cmd(
            [docker, "-H", target_slot.docker_host, "network", "prune", "-f"],
            timeout=15.0,
        )
        # Without -a, this only removes unnamed volumes. Check the result, not the exit code.
        await self._run_short_cmd(
            [docker, "-H", target_slot.docker_host, "volume", "prune", "-af"],
            timeout=120.0,
        )
        rc, out = await self._run_short_cmd(
            [docker, "-H", target_slot.docker_host, "volume", "ls", "-q"],
            timeout=15.0,
        )
        if rc != 0 or _matching_lines(_VOLUME_NAME_RE, out):
            logger.error("Volumes could not be cleared on %s: %s", target_slot.slot_id, out.strip())
            return ignore_errors
        return True

    async def _run_short_cmd(
        self, cmd: list[str], *, timeout: float = 15.0
    ) -> tuple[int, str]:
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return int(proc.returncode or 0), stdout_bytes.decode("utf-8", errors="replace")
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            raise
        except asyncio.TimeoutError:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            return 1, f"Command timed out after {timeout:.1f}s"
        except Exception as exc:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            return 1, str(exc)

    @staticmethod
    def _rmtree_force(path: Path) -> None:
        if not path.exists() and not path.is_symlink():
            return
        if path.is_symlink() or not path.is_dir():
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            return
        for dirpath, _, filenames in os.walk(path):
            with contextlib.suppress(OSError):
                os.chmod(dirpath, stat.S_IRWXU)
            for fn in filenames:
                with contextlib.suppress(OSError):
                    os.chmod(os.path.join(dirpath, fn), stat.S_IRWXU)
        shutil.rmtree(path, ignore_errors=True)

    @classmethod
    def _clear_directory_children(cls, root: Path) -> None:
        if not root.exists():
            return
        for child in root.iterdir():
            if child.is_dir() and not child.is_symlink():
                cls._rmtree_force(child)
            else:
                child.unlink(missing_ok=True)

    async def _deliver_callback(
        self, callback_url: str | None, run_id: str, status: str
    ) -> None:
        if not callback_url:
            return
        if not self.db.claim_callback_delivery(run_id):
            return
        payload: dict[str, Any] = {"run_id": run_id, "status": status}
        payload.update(self._callback_result_details(run_id))
        allow_loopback = self.settings.allow_loopback_callbacks
        try:
            validate_callback_url(callback_url, allow_loopback=allow_loopback)
            parsed = urlparse(callback_url)
            hostname = parsed.hostname or ""
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            addr_infos = await asyncio.get_running_loop().getaddrinfo(
                hostname, port, type=socket.SOCK_STREAM
            )
            if not addr_infos:
                raise ValueError(f"Could not resolve callback host '{hostname}'")
            for info in addr_infos:
                raw_ip = info[4][0]
                ip_obj = ipaddress.ip_address(raw_ip.split("%", 1)[0])
                if is_disallowed_callback_ip(ip_obj, allow_loopback=allow_loopback):
                    raise ValueError(
                        f"Refusing callback to disallowed address {ip_obj}"
                    )
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                resp = await client.post(callback_url, json=payload)
                self.db.set_callback_status(run_id, f"http_{resp.status_code}")
        except asyncio.CancelledError:
            # Release claim so a restarted worker can retry delivery instead of leaving 'sending' stuck.
            with contextlib.suppress(Exception):
                self.db.set_callback_status(run_id, None)
            raise
        except Exception as exc:
            logger.warning("Callback delivery failed for %s: %s", run_id, exc)
            self.db.set_callback_status(run_id, "delivery_failed")

    async def _check_for_reusable_result(
        self,
        *,
        run_row: dict[str, Any],
        repo_row: dict[str, Any],
        slot: Slot,
        commit_sha: str,
        secrets_dict: dict[str, str],
        workspace_dir: Path,
        workflow_arg: str | None,
        ram_mb: int | None,
        cpus: float | None,
        untrusted: bool = False,
        **context: Any,
    ) -> bool:
        """Raise _ResultReused if an identical recent run passed and the repository allows reuse.

        Runs after checkout (when the commit is known) and before act starts. Returns True when
        the key couldn't be made only because the runner image isn't on the slot yet, so it can
        be stored after a pass.
        """
        hours = int(repo_row.get("reuse_max_age_hours") or 0)
        if hours <= 0:
            return False
        run_id = run_row["id"]

        def note(text: str) -> None:
            self._append_system_step(
                run_id,
                step_id="reuse",
                step_name="Reuse a recent passing result",
                status="skipped",
                text=text + "\n",
            )

        if untrusted:
            # Fork code never gets a result it didn't produce, and its result is never stored
            # for others (ACT-3).
            note("Not reused, because fork pull request runs always run.")
            return False
        reason = deployment_reason(
            run_row.get("event_name"), read_workflow_texts(workspace_dir, workflow_arg)
        )
        if reason:
            note(f"Not reused, because {reason}. Deployments always run.")
            return False
        key, why_not = await self._reuse_key_for_run(
            run_row=run_row,
            repo_row=repo_row,
            slot=slot,
            commit_sha=commit_sha,
            secrets_dict=secrets_dict,
            workflow_arg=workflow_arg,
            ram_mb=ram_mb,
            cpus=cpus,
            untrusted=untrusted,
            **context,
        )
        if key is None:
            note(f"Not reused, because {why_not}.")
            return why_not == _IMAGE_NOT_PULLED
        self.db.set_run_reuse_key(run_id, key)
        if run_row.get("skip_reuse"):
            note("Not reused, because this run asked to always run.")
            return False
        original = self.db.find_reusable_run(
            repo_id=repo_row["id"],
            reuse_key=key,
            is_private=bool(run_row.get("is_private")),
            finished_since=reuse_cutoff_iso(hours),
            exclude_run_id=run_id,
        )
        if original is None:
            note(f"No identical run passed in the last {hours} hours, so this one runs.")
            return False
        raise _ResultReused(original["id"], str(original.get("finished_at") or ""))

    async def _reuse_key_for_run(
        self,
        *,
        run_row: dict[str, Any],
        repo_row: dict[str, Any],
        slot: Slot,
        commit_sha: str,
        secrets_dict: dict[str, str],
        workflow_arg: str | None,
        ram_mb: int | None,
        cpus: float | None,
        job_firewall: bool = False,
        allowed_networks: list[str] | None = None,
        pr_commit: dict[str, Any] | None = None,
        untrusted: bool = False,
        cache_plan: CacheAccess | None = None,
    ) -> tuple[str | None, str]:
        """The keyed hash of everything that affects this run, or (None, why not)."""
        act_version = await self._act_version()
        if not act_version:
            return None, "the act version couldn't be read"
        default_image = str(repo_row["default_image"])
        image_id = await self._image_id(slot, default_image)
        if not image_id:
            return None, _IMAGE_NOT_PULLED
        payload: dict[str, Any] = {}
        if run_row.get("encrypted_payload"):
            payload = json.loads(self.secret_box.decrypt_str(run_row["encrypted_payload"]))
        overlay = payload.get("overlay") if isinstance(payload.get("overlay"), dict) else {}
        inputs = ReuseInputs(
            act_ci_version=ACT_CI_VERSION,
            repo_id=int(repo_row["id"]),
            git_url=str(repo_row["git_url"]),
            commit_sha=commit_sha,
            workflow_path=run_row.get("workflow_path"),
            workflow_arg=workflow_arg,
            event_name=run_row.get("event_name"),
            job=run_row.get("job_filter"),
            overlay={str(k): str(v) for k, v in overlay.items()},
            replacement_workflow=payload.get("replacement_workflow") or None,
            secrets=dict(secrets_dict),
            default_image=default_image,
            image_id=image_id,
            platform_labels=ACT_PLATFORM_LABELS,
            act_version=act_version,
            ram_mb=ram_mb,
            cpus=cpus,
            budgets_enabled=self.settings.budgets_enabled,
            allow_dind=bool(self.settings.allow_dind_jobs and repo_row.get("allow_dind")),
            concurrent_jobs=max(1, self.settings.concurrent_jobs),
            artifact_server=artifact_server_enabled(self.settings),
            timeout_seconds=max(1, int(repo_row.get("timeout_seconds") or 1800)),
            is_private=bool(run_row.get("is_private")),
            job_firewall=job_firewall,
            allowed_networks=tuple(allowed_networks or ()),
            pull_request=tuple(
                (field, str(pr_commit.get(field) or ""))
                for field in ("pr_number", "head_ref", "base_ref", "head_repo", "is_fork")
            )
            if pr_commit
            else (),
            untrusted=untrusted,
            cache_read_scopes=cache_plan.read_scopes if cache_plan else (),
            cache_save_scope=cache_plan.save_scope if cache_plan else None,
        )
        return compute_reuse_key(self.secret_box.derive_run_reuse_secret(), inputs), ""

    async def _act_version(self) -> str | None:
        if self._act_version_cache is None:
            rc, out = await self._run_short_cmd([self.settings.act_binary, "--version"])
            if rc == 0:
                self._act_version_cache = parse_act_version(out)
        return self._act_version_cache

    async def _image_id(self, slot: Slot, image: str) -> str | None:
        """The runner image's ID (digest) on the slot's Docker, or None if it isn't there."""
        docker = self.settings.docker_binary
        if not image or image.startswith("-") or not shutil.which(docker):
            return None
        rc, out = await self._run_short_cmd(
            [docker, "-H", slot.docker_host, "image", "inspect", "--format", "{{.Id}}", image]
        )
        return parse_image_id(out) if rc == 0 else None

    # ---- Runner image built from the repository (ACT-41) ----

    async def _runner_image_for_run(
        self,
        *,
        run_id: str,
        repo_row: dict[str, Any],
        slot_state: SlotState,
        workspace_dir: Path,
        run_tmp_dir: Path,
        masker: SecretMasker,
        deadline: float,
        untrusted: bool,
        ram_mb: int | None,
        cpus: float | None,
    ) -> str | None:
        """The image to use instead of the repository's default runner image, or None.

        Raises _RunnerBuildFailed if the build fails and the repository fails runs then, and
        _RunCancelled or _RunTimedOut if the run stops during the build.
        """
        mode = str(repo_row.get("runner_build") or runner_build.MODE_OFF)
        if mode not in (runner_build.MODE_FALLBACK, runner_build.MODE_FAIL):
            return None
        default_image = str(repo_row["default_image"])

        def step(status: str, text: str, exit_code: int | None = None) -> None:
            self._append_system_step(
                run_id,
                step_id="runner-image",
                step_name="Build runner image",
                status=status,
                exit_code=exit_code,
                text=text,
            )

        if not runner_build.dockerfile_present(workspace_dir):
            step(
                "skipped",
                f"This commit has no {runner_build.DOCKERFILE_PATH}, so jobs use the "
                f"repository's default runner image, {default_image}.\n",
            )
            return None
        if untrusted:
            # Fork code never builds, so it can't put an image under a tag trusted runs reuse.
            step(
                "skipped",
                "Fork pull request runs don't build the runner image, so jobs use the "
                f"repository's default runner image, {default_image}.\n",
            )
            return None
        step("running", f"Building the runner image from {runner_build.DOCKERFILE_PATH}.\n")
        try:
            return await self._build_runner_image(
                run_id=run_id,
                repo_id=int(repo_row["id"]),
                slot_state=slot_state,
                workspace_dir=workspace_dir,
                run_tmp_dir=run_tmp_dir,
                masker=masker,
                deadline=deadline,
                ram_mb=ram_mb,
                cpus=cpus,
                step=step,
            )
        except RunnerBuildError as exc:
            reason = masker.mask(str(exc))
            if mode == runner_build.MODE_FAIL:
                step(
                    "failed",
                    f"{reason}\nThe run stops here: this repository fails runs whose runner "
                    "image can't be built.\n",
                    exit_code=1,
                )
                raise _RunnerBuildFailed(f"The runner image couldn't be built: {reason}") from None
            step(
                "failed",
                f"{reason}\nWARNING: jobs use the repository's default runner image, "
                f"{default_image}, instead of the image from {runner_build.DOCKERFILE_PATH}.\n",
                exit_code=1,
            )
            return None

    async def _build_runner_image(
        self,
        *,
        run_id: str,
        repo_id: int,
        slot_state: SlotState,
        workspace_dir: Path,
        run_tmp_dir: Path,
        masker: SecretMasker,
        deadline: float,
        ram_mb: int | None,
        cpus: float | None,
        step: Any,
    ) -> str:
        """Build the image, or reuse one built from the same files. Returns its tag."""
        slot = slot_state.slot
        docker = self.settings.docker_binary
        if not shutil.which(docker):
            raise RunnerBuildError("The docker command isn't installed, so nothing can be built")
        build_dir = run_tmp_dir / "runner-build"
        try:
            context = await asyncio.to_thread(
                runner_build.prepare_context, workspace_dir, build_dir / "context"
            )
        except OSError as exc:
            raise RunnerBuildError(
                f"Couldn't copy {runner_build.CONTEXT_DIR}: {exc.strerror or exc}"
            ) from None
        tag = runner_build.image_tag(repo_id, context.digest)
        records = slot.runner_images_path
        recorded = await asyncio.to_thread(runner_build.recorded_image_id, records, tag)
        current = await self._image_id(slot, tag)
        if current and current == recorded:
            # The limit may be lower than when it was built.
            await self._check_runner_image_size(slot, tag)
            await self._record_image_use(slot, {tag})
            step(
                "passed",
                f"Using {tag}, built earlier on this slot from the same files.\n",
                exit_code=0,
            )
            return tag
        if current:
            # Something else put an image under the tag, such as a job allowed to use Docker.
            step("running", f"{tag} is on this slot but Act-CI didn't build it, so it's rebuilt.\n")
        limited = self.settings.budgets_enabled
        step(
            "running",
            f"Building {tag} from {context.file_count} file(s) "
            f"({context.total_bytes} bytes) in {runner_build.CONTEXT_DIR}. The build gets no "
            "secrets, credentials or build arguments"
            + (f", and at most {ram_mb} MB RAM and {cpus:g} CPUs" if limited else "")
            + ".\n",
        )
        cmd = runner_build.build_command(
            docker,
            slot.docker_host,
            tag=tag,
            context=context,
            ram_mb=ram_mb if limited else None,
            cpus=cpus if limited else None,
        )
        log = runner_build.BuildLog(lambda text: step("running", text), masker.mask)
        loop = asyncio.get_running_loop()

        def stop_reason() -> str | None:
            if self._is_cancelled(run_id, slot_state):
                return "cancelled"
            if loop.time() >= deadline:
                return "timed_out"
            return None

        try:
            rc, stopped = await self._run_build_process(
                cmd,
                env=runner_build.build_env(build_dir / "home"),
                cwd=context.folder,
                on_output=log.feed,
                stop_reason=stop_reason,
                timeout=runner_build.BUILD_TIMEOUT_SECONDS,
            )
        finally:
            log.flush()
        if stopped == "cancelled":
            step("cancelled", "The build was stopped.\n")
            raise _RunCancelled()
        if stopped == "timed_out":
            step("cancelled", "The build was stopped: the run took too long.\n")
            raise _RunTimedOut()
        if stopped == "build_timeout":
            raise RunnerBuildError(
                f"The build took longer than {runner_build.BUILD_TIMEOUT_SECONDS // 60} minutes"
            )
        if rc != 0:
            raise RunnerBuildError(f"docker build failed with exit code {rc}")
        image_id = await self._image_id(slot, tag)
        if not image_id:
            raise RunnerBuildError(f"The build finished, but {tag} isn't on the slot")
        await self._check_runner_image_size(slot, tag)
        try:
            await asyncio.to_thread(
                runner_build.record_image, records, tag, image_id, now=time.time()
            )
        except OSError as exc:
            # The next run builds it again; this one can still use it.
            logger.warning("Could not save %s: %s", records, exc)
        await self._record_image_use(slot, {tag})
        removed = await self._remove_old_runner_images(slot, repo_id, tag)
        note = f" Deleted {len(removed)} older image(s) of this repository." if removed else ""
        step("passed", f"Built {tag}.{note}\n", exit_code=0)
        return tag

    async def _check_runner_image_size(self, slot: Slot, tag: str) -> None:
        """Delete the image and raise RunnerBuildError if it's over ACT_CI_RUNNER_BUILD_MAX_MB."""
        limit_mb = self.settings.runner_build_max_mb
        if limit_mb <= 0:
            return
        docker = self.settings.docker_binary
        rc, out = await self._run_short_cmd(
            [docker, "-H", slot.docker_host, "image", "inspect", "--format", "{{.Size}}", tag]
        )
        try:
            size = int(out.strip().splitlines()[0]) if rc == 0 else None
        except (ValueError, IndexError):
            size = None
        if size is None:
            raise RunnerBuildError(f"Couldn't read the size of {tag}, so it isn't used")
        if size <= limit_mb * 1024 * 1024:
            return
        await self._run_short_cmd([docker, "-H", slot.docker_host, "image", "rm", "--force", tag])
        with contextlib.suppress(OSError):
            await asyncio.to_thread(runner_build.forget_images, slot.runner_images_path, {tag})
        raise RunnerBuildError(
            f"The image is {size / (1024 * 1024):.0f} MB, more than the limit of {limit_mb} MB "
            "(ACT_CI_RUNNER_BUILD_MAX_MB), so it was deleted"
        )

    async def _remove_old_runner_images(self, slot: Slot, repo_id: int, keep_tag: str) -> list[str]:
        """Keep at most MAX_IMAGES_PER_REPO built images of the repository on the slot."""
        docker = self.settings.docker_binary
        repository = f"{runner_build.IMAGE_REPOSITORY_PREFIX}/{int(repo_id)}"
        rc, out = await self._run_short_cmd(
            [docker, "-H", slot.docker_host, "image", "ls", "--format",
             "{{.Repository}}:{{.Tag}}", repository]
        )
        tags = {line.strip() for line in out.splitlines()} if rc == 0 else set()
        records = await asyncio.to_thread(
            runner_build.load_recorded_images, slot.runner_images_path
        )
        tags |= set(records)
        removed = []
        for old in runner_build.old_repo_images(tags, records, repo_id, keep_tag):
            rm_rc, rm_out = await self._run_short_cmd(
                [docker, "-H", slot.docker_host, "image", "rm", old]
            )
            if rm_rc == 0 or "No such image" in rm_out:
                removed.append(old)
            else:
                logger.warning("Could not delete the old runner image %s: %s", old, rm_out.strip())
        if removed:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(
                    runner_build.forget_images, slot.runner_images_path, set(removed)
                )
        return removed

    async def _run_build_process(
        self,
        cmd: list[str],
        *,
        env: dict[str, str],
        cwd: Path,
        on_output: Any,
        stop_reason: Any,
        timeout: float,
    ) -> tuple[int, str | None]:
        """Run ``docker build``, passing its output on as it comes.

        Returns (exit code, why it was stopped or None). Stops it when ``stop_reason()`` gives a
        reason, or with "build_timeout" after ``timeout`` seconds.
        """
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )

        async def read() -> None:
            assert proc.stdout is not None
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while chunk := await proc.stdout.read(64 * 1024):
                on_output(decoder.decode(chunk))
            on_output(decoder.decode(b"", final=True))

        reader = asyncio.create_task(read())
        waiter = asyncio.create_task(proc.wait())
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        stopped: str | None = None
        try:
            while True:
                done, _ = await asyncio.wait({waiter}, timeout=0.5)
                if done:
                    break
                stopped = stop_reason() or ("build_timeout" if loop.time() >= end else None)
                if stopped:
                    break
        finally:
            if proc.returncode is None:
                await self._terminate_process_group(proc)
            for task in (reader, waiter):
                if not task.done():
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(task, timeout=3.0)
                if not task.done():
                    task.cancel()
        return int(proc.returncode if proc.returncode is not None else 1), stopped

    def _callback_result_details(self, run_id: str) -> dict[str, Any]:
        """Extra callback fields, so a partial run is never read as a full pass."""
        row = self.db.get_run(run_id) or {}
        details: dict[str, Any] = {}
        if row.get("job_filter"):
            details["partial"] = True
            details["job"] = row["job_filter"]
        if row.get("reused_from_run_id"):
            details["reused_from_run_id"] = row["reused_from_run_id"]
        return details


_IMAGE_NOT_PULLED = "the runner image isn't on this slot yet"


class _ResultReused(Exception):
    def __init__(self, original_run_id: str, finished_at: str) -> None:
        super().__init__(original_run_id)
        self.original_run_id = original_run_id
        self.finished_at = finished_at


class _RunCancelled(Exception):
    pass


class _RunTimedOut(Exception):
    pass


class _WorkflowRefused(Exception):
    """The workflow asks for Docker access the run doesn't have."""


class _RunnerBuildFailed(Exception):
    """The repository's runner image couldn't be built, and the repository fails the run."""


class _ArtifactUploadsStopped(Exception):
    """Jobs uploaded more artifacts than allowed, and act had to be stopped to end it."""


class _CloneFailed(Exception):
    def __init__(self, exit_code: int, message: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
