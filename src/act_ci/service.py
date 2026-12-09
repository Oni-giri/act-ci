"""Core business logic, RBAC enforcement, audit logging, and sanitization."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import math
import posixpath
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import IO, Any, Callable
from urllib.parse import urlparse

_UNSET: Any = object()

from act_ci.artifact_reports import iter_artifact_reports
from act_ci.artifacts import ArtifactStore, KeptFile
from act_ci.config import DEFAULT_RUNNER_IMAGE, DEFAULT_TIMEOUT_SECONDS, Settings
from act_ci import github_store, rerun_failed
from act_ci.git_refs import unsafe_ref_reason
from act_ci.failed_tests import RunFailuresResponse, build_run_failures
from act_ci.failures_cache import RunFailuresCache
from act_ci.job_network import parse_networks
from act_ci.db import (
    LOG_CLEARED_PREFIX,
    VALID_CREDENTIAL_TYPES,
    VALID_ROLES,
    TERMINAL_RUN_STATUSES,
    VALID_RUN_STATUSES,
    Database,
)
from act_ci.models import (
    ApiError,
    ContainerPeakView,
    ForbiddenError,
    JobLogGroupView,
    NotFoundError,
    Principal,
    QueueStatusView,
    RegisterRepoRequest,
    RepoPublicView,
    RerunFailedJobsResponse,
    ResourceLimitsView,
    RunArtifactFileView,
    RunArtifactsView,
    RunLogsResponse,
    RunPublicView,
    RunResourceMetricsView,
    ServerLimitsView,
    SetResourceLimitsRequest,
    StepLogView,
    TriggerRunRequest,
    UnauthorizedError,
    ValidationApiError,
    WorkflowLimitView,
)
from act_ci.reuse import validate_reuse_hours
from act_ci import run_wait
from act_ci.run_wait import RunWaiters, RunWaitResult
from act_ci import runner_build
from act_ci.queue_policy import (
    DRAIN_WAIT_REASON,
    MAX_ACTIVE_RUNS_LIMIT,
    PRIORITY_MAX,
    PRIORITY_MIN,
    QueueControl,
    is_valid_branch_name,
    normalize_default_branch,
    outdated_branch_name,
)
from act_ci.security import (
    SecretBox,
    SecretMasker,
    generate_api_token,
    hash_api_token,
)

logger = logging.getLogger("act_ci.service")

REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
EVENT_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
SECRET_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
GROUP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


def job_status(step_statuses: list[str]) -> str:
    """A job's status from its steps' statuses (in the run page, logs, API and MCP)."""
    if "running" in step_statuses:
        return "running"
    if "failed" in step_statuses:
        return "failed"
    if "cancelled" in step_statuses:
        return "cancelled"
    if step_statuses and all(st == "skipped" for st in step_statuses):
        return "skipped"
    return "passed"


@dataclass(frozen=True)
class RunLogsRead:
    """A run's logs as ``get_run_logs`` returns them, with what they were built from.

    ``stored_steps`` holds the unmasked log text: keep it on the server.
    """

    logs: RunLogsResponse
    run: dict[str, Any]
    stored_steps: list[dict[str, Any]]
    masker: SecretMasker


def default_branch_group(branch: str) -> str:
    """The group a branch's runs get by default (ACT-25): the branch name when it's a valid
    group name, otherwise a valid name made from it plus a short hash, so every branch keeps
    its own group and "Re-run commit" can send the group back."""
    if GROUP_NAME_RE.match(branch):
        return branch
    digest = hashlib.sha256(branch.encode("utf-8")).hexdigest()[:12]
    readable = re.sub(r"[^A-Za-z0-9._:/-]+", "-", branch).lstrip("._:/-")[:100]
    return f"{readable}-{digest}" if readable else f"branch-{digest}"


# GitHub job IDs: start with a letter or '_', then letters, digits, '-' or '_'. The value is
# passed to act as an argument, so it must never start with '-'.
JOB_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,99}$")
# Choices offered by "Clear old logs" in the admin UI, in days.
LOG_RETENTION_CHOICES_DAYS = (7, 30, 90, 180, 365)
MAX_LOG_RETENTION_DAYS = 3650


def clean_runner_build_mode(value: Any) -> str:
    """off, fallback or fail (ACT-41), or ValidationApiError."""
    try:
        return runner_build.clean_mode(value)
    except ValueError as exc:
        raise ValidationApiError(str(exc)) from exc


def validate_job_allowed_networks(text: str) -> list[str]:
    try:
        return parse_networks(text)
    except ValueError as exc:
        raise ValidationApiError(f"Allowed private networks: {exc}") from exc


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def compute_duration_seconds(started_at: str | None, finished_at: str | None) -> float | None:
    start_dt = _parse_iso(started_at)
    if not start_dt:
        return None
    end_dt = _parse_iso(finished_at)
    if not end_dt:
        return None
    return max(0.0, round((end_dt - start_dt).total_seconds(), 2))


def validate_job_id(job: str | None) -> str | None:
    """Return a safe job ID for act's -j, None when no job was chosen."""
    if job is None:
        return None
    if not isinstance(job, str):
        raise ValidationApiError("job must be a string")
    if not job.strip():
        return None
    if job != job.strip() or not JOB_ID_RE.fullmatch(job):
        raise ValidationApiError(
            "job must be one job ID: start with a letter or '_', then use only letters, "
            "digits, '-' or '_' (up to 100 characters)"
        )
    return job


def validate_relative_workspace_path(rel_path: str, *, allow_git_dir: bool = False) -> str:
    """Ensure an overlay or workflow path stays strictly inside the workspace."""
    if not rel_path or "\x00" in rel_path:
        raise ValidationApiError("Invalid empty or null-byte file path")
    cleaned = rel_path.replace("\\", "/").strip()
    if cleaned.startswith("/") or cleaned.startswith("~"):
        raise ValidationApiError(f"Absolute paths are not allowed: {rel_path}")
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".", "..") or norm.startswith("../") or "/../" in f"/{norm}/":
        raise ValidationApiError(f"Path traversal is not allowed: {rel_path}")
    parts = norm.split("/")
    if not allow_git_dir and parts[0] == ".git":
        raise ValidationApiError("Overlay paths may not modify .git/")
    return norm


MAX_OVERLAY_FILES = 100
MAX_OVERLAY_FILE_BYTES = 1024 * 1024  # 1 MiB per file
MAX_OVERLAY_TOTAL_BYTES = 4 * 1024 * 1024  # 4 MiB total across overlay files
MAX_REPLACEMENT_WORKFLOW_BYTES = 512 * 1024  # 512 KiB

FORBIDDEN_CALLBACK_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "docker",
        "host.docker.internal",
        "gateway.docker.internal",
    }
)


def is_disallowed_callback_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_loopback: bool = False,
) -> bool:
    """Return True if an IP address must never receive runner webhook callbacks."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_link_local or ip.is_multicast:
        return True
    if ip.is_loopback and not allow_loopback:
        return True
    return False


def validate_callback_url(
    url: str | None, *, allow_loopback: bool = False
) -> str | None:
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValidationApiError("callback_url must be a valid http:// or https:// URL")
    if parsed.username or parsed.password:
        raise ValidationApiError("callback_url must not embed credentials")

    host_lower = parsed.hostname.lower().rstrip(".")
    if not allow_loopback and (
        host_lower in FORBIDDEN_CALLBACK_HOSTNAMES or host_lower.endswith(".localhost")
    ):
        raise ValidationApiError(
            f"callback_url target '{parsed.hostname}' is not permitted"
        )
    if host_lower in ("docker", "host.docker.internal", "gateway.docker.internal"):
        raise ValidationApiError(
            f"callback_url target '{parsed.hostname}' is not permitted"
        )

    try:
        ip_obj = ipaddress.ip_address(host_lower)
    except ValueError:
        ip_obj = None

    if ip_obj is not None and is_disallowed_callback_ip(
        ip_obj, allow_loopback=allow_loopback
    ):
        raise ValidationApiError(
            f"callback_url IP address '{parsed.hostname}' is not permitted"
        )
    return cleaned


class _SameReasonForEveryRun(dict):  # type: ignore[type-arg]
    """Wait reasons when every queued run waits for the same thing."""

    def __init__(self, reason: str) -> None:
        super().__init__()
        self.reason = reason

    def get(self, key: Any, default: Any = None) -> str:  # type: ignore[override]
        return self.reason


class CiService:
    """Single source of truth for RBAC, audit logging, repos, tokens, and runs."""

    def __init__(
        self,
        db: Database,
        secret_box: SecretBox,
        settings: Settings,
        on_run_enqueued: Callable[[], None] | None = None,
        on_run_cancel_requested: Callable[[str], None] | None = None,
        on_run_cancelled_immediately: Callable[[str | None, str, str], None] | None = None,
        get_healthy_slots: Callable[[], list[str]] | None = None,
        get_live_available_ram_mb: Callable[[], int | None] | None = None,
        queue_control: QueueControl | None = None,
        get_busy_slot_count: Callable[[], int] | None = None,
    ) -> None:
        self.db = db
        self.secret_box = secret_box
        self.settings = settings
        self.on_run_enqueued = on_run_enqueued
        self.on_run_cancel_requested = on_run_cancel_requested
        self.on_run_cancelled_immediately = on_run_cancelled_immediately
        self.get_healthy_slots = get_healthy_slots
        self.get_live_available_ram_mb = get_live_available_ram_mb
        self.queue_control = queue_control or QueueControl()
        self.get_busy_slot_count = get_busy_slot_count
        # Set by the app: forget what the worker keeps for a removed repository (ACT-41).
        self.on_repo_deleted: Callable[[int], Any] | None = None
        self.run_waiters = RunWaiters(
            max_seconds=settings.run_wait_max_seconds,
            max_waiters=settings.run_wait_max_waiters,
        )
        db.on_run_finished = self.run_waiters.notify

    # ---- Authentication & Audit ----

    def authenticate_bearer(
        self,
        authorization_header: str | None,
        *,
        source: str,
        attempted_action: str,
        repo_name: str | None = None,
        run_id: str | None = None,
    ) -> Principal:
        """Validate a bearer token. Records an audit row immediately on auth failure."""
        if not authorization_header:
            self.db.append_audit(
                source=source,
                token_id=None,
                token_name="<anonymous>",
                role=None,
                action=attempted_action,
                repo_name=repo_name,
                run_id=run_id,
                result="unauthorized:missing_token",
            )
            raise UnauthorizedError("Missing Authorization bearer token")

        parts = authorization_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            self.db.append_audit(
                source=source,
                token_id=None,
                token_name="<malformed>",
                role=None,
                action=attempted_action,
                repo_name=repo_name,
                run_id=run_id,
                result="unauthorized:malformed_header",
            )
            raise UnauthorizedError("Authorization header must be 'Bearer <token>'")

        raw_token = parts[1].strip()
        token_hash = hash_api_token(raw_token)
        token_row = self.db.get_token_by_hash(token_hash)
        if not token_row:
            self.db.append_audit(
                source=source,
                token_id=None,
                token_name="<invalid>",
                role=None,
                action=attempted_action,
                repo_name=repo_name,
                run_id=run_id,
                result="unauthorized:unknown_token",
            )
            raise UnauthorizedError("Invalid bearer token")

        if token_row["revoked_at"] is not None:
            self.db.append_audit(
                source=source,
                token_id=token_row["id"],
                token_name=token_row["name"],
                role=token_row["role"],
                action=attempted_action,
                repo_name=repo_name,
                run_id=run_id,
                result="unauthorized:revoked_token",
            )
            raise UnauthorizedError("Bearer token has been revoked")

        self.db.touch_token_last_used(token_row["id"])
        return Principal(
            role=token_row["role"],
            token_id=token_row["id"],
            token_name=token_row["name"],
            source=source,  # type: ignore[arg-type]
        )

    def _audit(
        self,
        principal: Principal,
        action: str,
        result: str,
        *,
        repo_name: str | None = None,
        run_id: str | None = None,
    ) -> None:
        if principal.source in ("api", "mcp"):
            self.db.append_audit(
                source=principal.source,
                token_id=principal.token_id,
                token_name=principal.token_name,
                role=principal.role,
                action=action,
                repo_name=repo_name,
                run_id=run_id,
                result=result,
            )

    def record_protocol_call(
        self,
        principal: Principal,
        action: str,
        result: str = "ok",
    ) -> None:
        """Audit non-CRUD MCP protocol actions (initialize, tools/list, ping, etc.)."""
        self._audit(principal, action, result)

    def _require_role(
        self,
        principal: Principal,
        allowed_roles: tuple[str, ...],
        *,
        action: str,
        repo_name: str | None = None,
        run_id: str | None = None,
    ) -> None:
        if principal.role not in allowed_roles:
            self._audit(
                principal,
                action,
                "denied:insufficient_role",
                repo_name=repo_name,
                run_id=run_id,
            )
            raise ForbiddenError(
                f"Role '{principal.role}' is not permitted to perform '{action}'"
            )

    # ---- Masker Construction ----

    def build_masker_for_repo(self, repo_row: dict[str, Any] | None) -> SecretMasker:
        values: list[str] = []
        if repo_row:
            cred = self.secret_box.decrypt_str(repo_row.get("encrypted_credential") or "")
            if cred:
                values.append(cred)
            sec_dict = self.secret_box.decrypt_dict(repo_row.get("encrypted_secrets") or "")
            values.extend(sec_dict.values())
        values.extend(self._global_git_credential_values())
        values.extend(self._github_secret_values())
        return SecretMasker(values)

    def build_global_masker(self) -> SecretMasker:
        values: list[str] = []
        for repo_row in self.db.list_repos():
            cred = self.secret_box.decrypt_str(repo_row.get("encrypted_credential") or "")
            if cred:
                values.append(cred)
            sec_dict = self.secret_box.decrypt_dict(repo_row.get("encrypted_secrets") or "")
            values.extend(sec_dict.values())
        values.extend(self._global_git_credential_values())
        values.extend(self._github_secret_values())
        return SecretMasker(values)

    def _global_git_credential_values(self) -> list[str]:
        """The account-wide Git credential, masked like a repository's own credential: runs of
        repositories using it mask it while they run, so pages and API answers must too."""
        row = self.db.get_global_git_credential() or {}
        value = self.secret_box.decrypt_str(row.get("encrypted_git_credential") or "")
        return [value] if value else []

    def _github_secret_values(self) -> list[str]:
        from act_ci.github_integration import github_secret_values

        return github_secret_values(self.db, self.secret_box)

    # ---- Admin: Tokens Management ----

    def create_token(self, *, name: str, role: str) -> tuple[dict[str, Any], str]:
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 128:
            raise ValidationApiError("Token name must be 1–128 characters")
        if role not in VALID_ROLES:
            raise ValidationApiError(f"Role must be one of {VALID_ROLES}")
        raw_token, token_hash, token_prefix = generate_api_token()
        row = self.db.insert_token(
            name=clean_name,
            role=role,
            token_hash=token_hash,
            token_prefix=token_prefix,
        )
        return row, raw_token

    def list_tokens(self) -> list[dict[str, Any]]:
        return self.db.list_tokens()

    def revoke_token(self, token_id: int) -> bool:
        return self.db.revoke_token(token_id)

    # ---- Admin: fair queue settings (active run limits and priorities) ----

    @staticmethod
    def clean_queue_limits(max_active_runs: Any, queue_priority: Any) -> tuple[int | None, int]:
        """Validate a max active runs value (blank means no limit) and a priority."""
        clean_max: int | None = None
        if max_active_runs is not None and str(max_active_runs).strip() != "":
            if isinstance(max_active_runs, (bool, float)):
                raise ValidationApiError("Max active runs must be a whole number")
            try:
                clean_max = int(str(max_active_runs).strip())
            except ValueError as exc:
                raise ValidationApiError("Max active runs must be a whole number") from exc
            if not 1 <= clean_max <= MAX_ACTIVE_RUNS_LIMIT:
                raise ValidationApiError(
                    f"Max active runs must be between 1 and {MAX_ACTIVE_RUNS_LIMIT}, or blank for no limit"
                )
        clean_priority = 0
        if queue_priority is not None and str(queue_priority).strip() != "":
            if isinstance(queue_priority, (bool, float)):
                raise ValidationApiError("Priority must be a whole number")
            try:
                clean_priority = int(str(queue_priority).strip())
            except ValueError as exc:
                raise ValidationApiError("Priority must be a whole number") from exc
            if not PRIORITY_MIN <= clean_priority <= PRIORITY_MAX:
                raise ValidationApiError(
                    f"Priority must be between {PRIORITY_MIN} and {PRIORITY_MAX}"
                )
        return clean_max, clean_priority

    def set_repo_queue_limits_admin(
        self, repo_id: int, *, max_active_runs: Any, queue_priority: Any
    ) -> None:
        clean_max, clean_priority = self.clean_queue_limits(max_active_runs, queue_priority)
        if not self.db.set_repo_queue_limits(
            repo_id, max_active_runs=clean_max, queue_priority=clean_priority
        ):
            raise NotFoundError(f"Repository id={repo_id} not found")
        if self.on_run_enqueued:
            self.on_run_enqueued()  # a higher limit may let queued runs start now

    def clean_branch_rules(self, default_branch: Any) -> str:
        clean = normalize_default_branch(str(default_branch or ""))
        if clean and (not is_valid_branch_name(clean) or unsafe_ref_reason(clean)):
            raise ValidationApiError(f"Invalid default branch name: {clean}")
        return clean

    def set_repo_branch_rules_admin(
        self, repo_id: int, *, cancel_outdated_branches: bool, default_branch: Any
    ) -> None:
        clean = self.clean_branch_rules(default_branch)
        if not self.db.set_repo_branch_rules(
            repo_id,
            cancel_outdated_branches=bool(cancel_outdated_branches),
            default_branch=clean,
        ):
            raise NotFoundError(f"Repository id={repo_id} not found")

    def set_token_queue_limits_admin(
        self, token_id: int, *, max_active_runs: Any, queue_priority: Any
    ) -> None:
        clean_max, clean_priority = self.clean_queue_limits(max_active_runs, queue_priority)
        if not self.db.set_token_queue_limits(
            token_id, max_active_runs=clean_max, queue_priority=clean_priority
        ):
            raise NotFoundError(f"Token id={token_id} not found")
        if self.on_run_enqueued:
            self.on_run_enqueued()

    # ---- Admin: Repos Management ----

    def _validate_git_url(self, git_url: str) -> str:
        clean = git_url.strip()
        if not clean or len(clean) > 2048:
            raise ValidationApiError("git_url is required")
        if clean.startswith("-"):
            raise ValidationApiError("git_url cannot start with '-'")
        if clean.startswith(("https://", "http://", "ssh://", "git@")):
            return clean
        if self.settings.allow_local_repos and (
            clean.startswith("file://") or clean.startswith("/")
        ):
            return clean
        raise ValidationApiError(
            "git_url must be an https://, ssh://, or git@ repository URL"
        )

    @staticmethod
    def _validate_optional_resource_limits(
        ram_mb: Any, cpus: Any
    ) -> tuple[int | None, float | None]:
        clean_ram: int | None = None
        if ram_mb is not None:
            if isinstance(ram_mb, (bool, float)):
                raise ValidationApiError("ram_mb must be an integer between 64 and 1048576")
            try:
                clean_ram = int(ram_mb)
            except (ValueError, TypeError, OverflowError) as exc:
                raise ValidationApiError(
                    "ram_mb must be an integer between 64 and 1048576"
                ) from exc
            if clean_ram < 64 or clean_ram > 1048576:
                raise ValidationApiError("ram_mb must be between 64 and 1048576")
        clean_cpus: float | None = None
        if cpus is not None:
            if isinstance(cpus, bool):
                raise ValidationApiError("cpus must be a finite number between 0 (exclusive) and 256")
            try:
                clean_cpus = float(cpus)
            except (ValueError, TypeError) as exc:
                raise ValidationApiError(
                    "cpus must be a finite number between 0 (exclusive) and 256"
                ) from exc
            if not math.isfinite(clean_cpus) or clean_cpus <= 0 or clean_cpus > 256:
                raise ValidationApiError("cpus must be a finite number between 0 (exclusive) and 256")
        return clean_ram, clean_cpus

    def _validate_against_server_budget(
        self, ram_mb: int | None, cpus: float | None
    ) -> None:
        if not self.settings.budgets_enabled:
            return
        assert self.settings.ram_budget_mb is not None and self.settings.cpu_budget is not None
        if ram_mb is not None and ram_mb > self.settings.ram_budget_mb:
            raise ValidationApiError(
                f"Requested RAM ({ram_mb} MB) exceeds server run budget ({self.settings.ram_budget_mb} MB)"
            )
        if cpus is not None and cpus > self.settings.cpu_budget + 1e-9:
            raise ValidationApiError(
                f"Requested CPUs ({cpus:g}) exceeds server CPU budget ({self.settings.cpu_budget:g})"
            )

    def create_repo_admin(
        self,
        *,
        name: str,
        git_url: str,
        credential_type: str = "global",
        credential_value: str = "",
        default_image: str = DEFAULT_RUNNER_IMAGE,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        allow_dind: bool = False,
        default_ram_mb: int | None = None,
        default_cpus: float | None = None,
        secrets_dict: dict[str, str] | None = None,
        reuse_max_age_hours: Any = 0,
        default_branch_secret_keys: Any = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not REPO_NAME_RE.match(clean_name):
            raise ValidationApiError(
                "Repo name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
            )
        if self.db.get_repo_by_name(clean_name):
            raise ValidationApiError(f"Repository '{clean_name}' already exists")
        clean_url = self._validate_git_url(git_url)
        if credential_type not in VALID_CREDENTIAL_TYPES:
            raise ValidationApiError(f"Invalid credential_type: {credential_type}")
        clean_image = default_image.strip() or self.settings.default_runner_image
        if timeout_seconds < 1 or timeout_seconds > 86400:
            raise ValidationApiError("timeout_seconds must be between 1 and 86400")
        clean_ram, clean_cpus = self._validate_optional_resource_limits(
            default_ram_mb, default_cpus
        )
        self._validate_against_server_budget(clean_ram, clean_cpus)
        clean_reuse_hours = self._validate_reuse_hours(reuse_max_age_hours)

        enc_cred = ""
        if credential_type in ("token", "deploy_key"):
            if credential_value.strip():
                enc_cred = self.secret_box.encrypt_str(credential_value.strip())
            else:
                raise ValidationApiError(
                    "Credential value is required when credential_type is set"
                )

        cleaned_secrets = self._validate_secrets_dict(secrets_dict or {})
        enc_secrets = self.secret_box.encrypt_dict(cleaned_secrets)
        secret_keys_json = json.dumps(sorted(cleaned_secrets.keys()))
        effective_dind = bool(allow_dind and self.settings.allow_dind_jobs)

        created = self.db.create_repo(
            name=clean_name,
            git_url=clean_url,
            credential_type=credential_type,
            encrypted_credential=enc_cred,
            default_image=clean_image,
            timeout_seconds=timeout_seconds,
            encrypted_secrets=enc_secrets,
            secret_keys_json=secret_keys_json,
            allow_dind=effective_dind,
            default_ram_mb=clean_ram,
            default_cpus=clean_cpus,
            default_branch_secret_keys=self._secret_marks(
                default_branch_secret_keys, json.loads(secret_keys_json)
            ),
        )
        if clean_reuse_hours:
            self.db.set_repo_reuse_max_age_hours(created["id"], clean_reuse_hours)
            created = self.db.get_repo_by_id(created["id"]) or created
        return created

    def update_repo_admin(
        self,
        repo_id: int,
        *,
        name: str,
        git_url: str,
        credential_type: str,
        credential_value: str | None = None,
        keep_existing_credential: bool = True,
        default_image: str = DEFAULT_RUNNER_IMAGE,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        allow_dind: bool | None = None,
        default_ram_mb: Any = _UNSET,
        default_cpus: Any = _UNSET,
        keep_existing_resource_limits: bool = True,
        secrets_updates: dict[str, str] | None = None,
        replace_secrets: bool = False,
        remove_secret_keys: list[str] | None = None,
        reuse_max_age_hours: Any = None,
        default_branch_secret_keys: Any = None,
    ) -> dict[str, Any]:
        existing = self.db.get_repo_by_id(repo_id)
        if not existing:
            raise NotFoundError(f"Repository id={repo_id} not found")

        clean_name = name.strip()
        if not REPO_NAME_RE.match(clean_name):
            raise ValidationApiError(
                "Repo name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
            )
        by_name = self.db.get_repo_by_name(clean_name)
        if by_name and by_name["id"] != repo_id:
            raise ValidationApiError(f"Repository '{clean_name}' already exists")

        clean_url = self._validate_git_url(git_url)
        if credential_type not in VALID_CREDENTIAL_TYPES:
            raise ValidationApiError(f"Invalid credential_type: {credential_type}")
        clean_image = default_image.strip() or self.settings.default_runner_image
        if timeout_seconds < 1 or timeout_seconds > 86400:
            raise ValidationApiError("timeout_seconds must be between 1 and 86400")

        if default_ram_mb is _UNSET:
            eff_ram = existing.get("default_ram_mb") if keep_existing_resource_limits else None
        else:
            eff_ram = default_ram_mb
        if default_cpus is _UNSET:
            eff_cpus = existing.get("default_cpus") if keep_existing_resource_limits else None
        else:
            eff_cpus = default_cpus
        clean_ram, clean_cpus = self._validate_optional_resource_limits(eff_ram, eff_cpus)
        self._validate_against_server_budget(clean_ram, clean_cpus)
        clean_reuse_hours = (
            None
            if reuse_max_age_hours is None
            else self._validate_reuse_hours(reuse_max_age_hours)
        )

        if credential_type in ("none", "global"):
            enc_cred = ""
        elif credential_value and credential_value.strip():
            enc_cred = self.secret_box.encrypt_str(credential_value.strip())
        elif keep_existing_credential and existing["encrypted_credential"]:
            enc_cred = existing["encrypted_credential"]
        else:
            raise ValidationApiError("Credential value is required when credential_type is set")

        if replace_secrets:
            merged_secrets: dict[str, str] = {}
        else:
            merged_secrets = self.secret_box.decrypt_dict(existing["encrypted_secrets"])

        for k in remove_secret_keys or []:
            merged_secrets.pop(k, None)

        if secrets_updates:
            validated_updates = self._validate_secrets_dict(secrets_updates)
            merged_secrets.update(validated_updates)

        enc_secrets = self.secret_box.encrypt_dict(merged_secrets)
        secret_keys_json = json.dumps(sorted(merged_secrets.keys()))
        if not self.settings.allow_dind_jobs:
            effective_dind = False
        elif allow_dind is None:
            effective_dind = bool(existing.get("allow_dind"))
        else:
            effective_dind = bool(allow_dind)

        updated = self.db.update_repo(
            repo_id,
            name=clean_name,
            git_url=clean_url,
            credential_type=credential_type,
            encrypted_credential=enc_cred,
            default_image=clean_image,
            timeout_seconds=timeout_seconds,
            encrypted_secrets=enc_secrets,
            secret_keys_json=secret_keys_json,
            allow_dind=effective_dind,
            default_ram_mb=clean_ram,
            default_cpus=clean_cpus,
            default_branch_secret_keys=self._secret_marks(
                default_branch_secret_keys, merged_secrets.keys()
            ),
        )
        if not updated:
            raise NotFoundError(f"Repository id={repo_id} not found")
        if clean_reuse_hours is not None:
            self.db.set_repo_reuse_max_age_hours(repo_id, clean_reuse_hours)
            updated = self.db.get_repo_by_id(repo_id) or updated
        return updated

    @staticmethod
    def _validate_reuse_hours(value: Any) -> int:
        try:
            return validate_reuse_hours(value)
        except ValueError as exc:
            raise ValidationApiError(str(exc)) from exc

    @staticmethod
    def _secret_marks(keys: Any, stored: Any) -> list[str] | None:
        """Checked "default branch only" marks for secrets that exist, or None to keep the
        repository's marks as they are."""
        if keys is None:
            return None
        clean: list[str] = []
        for raw in keys:
            key = str(raw).strip()
            if not key:
                continue
            if not SECRET_KEY_RE.match(key):
                raise ValidationApiError(
                    f"Invalid secret name '{key}': must match ^[A-Za-z_][A-Za-z0-9_]*$"
                )
            clean.append(key)
        existing = set(stored)
        return [k for k in clean if k in existing]

    def set_default_branch_secret_keys_admin(self, repo_id: int, keys: Any) -> None:
        """Mark which secrets only runs of the default branch's latest commit get."""
        clean: list[str] = []
        for raw in keys:
            key = str(raw).strip()
            if not key:
                continue
            if not SECRET_KEY_RE.match(key):
                raise ValidationApiError(
                    f"Invalid secret name '{key}': must match ^[A-Za-z_][A-Za-z0-9_]*$"
                )
            clean.append(key)
        repo = self.db.get_repo_by_id(repo_id)
        if not repo:
            raise NotFoundError(f"Repository id={repo_id} not found")
        # Only keep marks for secrets that exist, so a secret added later isn't marked by surprise.
        stored = set(json.loads(repo.get("secret_keys_json") or "[]"))
        self.db.set_repo_default_branch_secret_keys(
            repo_id, [k for k in clean if k in stored]
        )

    def set_job_allowed_networks_admin(self, repo_id: int, text: str) -> list[str]:
        """Set the private networks this repository's jobs may reach, besides the server's."""
        networks = validate_job_allowed_networks(text)
        if not self.db.set_repo_job_allowed_networks(repo_id, networks):
            raise NotFoundError(f"Repository id={repo_id} not found")
        return networks

    def set_runner_build_admin(self, repo_id: int, mode: Any) -> str:
        """Turn building the runner image from .act-ci/runner.Dockerfile on or off (ACT-41)."""
        clean = clean_runner_build_mode(mode)
        if not self.db.set_repo_runner_build(repo_id, clean):
            raise NotFoundError(f"Repository id={repo_id} not found")
        return clean

    def set_workflow_resource_limit_admin(
        self,
        repo_id: int,
        workflow_path: str,
        *,
        ram_mb: int | None = None,
        cpus: float | None = None,
    ) -> dict[str, Any]:
        if not self.db.get_repo_by_id(repo_id):
            raise NotFoundError(f"Repository id={repo_id} not found")
        norm_wf = validate_relative_workspace_path(workflow_path)
        clean_ram, clean_cpus = self._validate_optional_resource_limits(ram_mb, cpus)
        if clean_ram is None and clean_cpus is None:
            raise ValidationApiError(
                "At least one of ram_mb or cpus must be provided for a workflow resource limit"
            )
        self._validate_against_server_budget(clean_ram, clean_cpus)
        return self.db.set_workflow_resource_limit(
            repo_id, norm_wf, ram_mb=clean_ram, cpus=clean_cpus
        )

    def delete_workflow_resource_limit_admin(
        self, repo_id: int, workflow_path: str
    ) -> bool:
        norm_wf = validate_relative_workspace_path(workflow_path)
        return self.db.delete_workflow_resource_limit(repo_id, norm_wf)

    def delete_repo_admin(self, repo_id: int) -> bool:
        run_ids = self._repo_run_ids(repo_id)
        with self.db.connection() as conn:
            active = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM runs WHERE repo_id = ? AND status IN ('queued', 'running')",
                    (repo_id,),
                ).fetchall()
            ]
        # Runs, steps, schedules (ACT-39) and artifact rows (ACT-36) go with the repository.
        deleted = self.db.delete_repo(repo_id)
        for run_id in active if deleted else ():
            self.run_waiters.notify(run_id)  # their waiters get "not found" now (ACT-38)
        if deleted and run_ids:
            # The database deletes the runs' artifact rows with them; delete the files too.
            try:
                self.artifact_store().delete_runs(run_ids)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Couldn't delete artifacts of a removed repository: %s", exc)
        if deleted and self.on_repo_deleted is not None:
            try:
                self.on_repo_deleted(repo_id)
            except Exception as exc:  # noqa: BLE001 - the repository is already removed
                logger.warning("Couldn't forget the removed repository's runner images: %s", exc)
        return deleted

    def _repo_run_ids(self, repo_id: int) -> list[str]:
        with self.db.connection() as conn:
            return [
                str(r["run_id"])
                for r in conn.execute(
                    "SELECT a.run_id FROM run_artifact_sets a JOIN runs r ON r.id = a.run_id "
                    "WHERE r.repo_id = ?",
                    (repo_id,),
                ).fetchall()
            ]

    # ---- Repository and workflow resource limits (UI, API and MCP) ----

    def _check_limits_fit_budget(self, ram_mb: int | None, cpus: float | None) -> None:
        """Explain clearly when a saved limit could never run on this server."""
        if not self.settings.budgets_enabled:
            return
        ram_budget = self.settings.ram_budget_mb
        cpu_budget = self.settings.cpu_budget
        if ram_mb is not None and ram_budget is not None and ram_mb > ram_budget:
            raise ValidationApiError(
                f"RAM limit {ram_mb} MB is more than the server's run RAM budget of "
                f"{ram_budget} MB (ACT_CI_RAM_BUDGET_MB). Use {ram_budget} MB or less."
            )
        if cpus is not None and cpu_budget is not None and cpus > cpu_budget + 1e-9:
            raise ValidationApiError(
                f"CPU limit {cpus:g} is more than the server's CPU budget of "
                f"{cpu_budget:g} (ACT_CI_CPU_BUDGET). Use {cpu_budget:g} or less."
            )

    def resource_limits_view(self, repo_row: dict[str, Any]) -> ResourceLimitsView:
        s = self.settings
        return ResourceLimitsView(
            repo=repo_row["name"],
            default_ram_mb=repo_row.get("default_ram_mb"),
            default_cpus=repo_row.get("default_cpus"),
            workflows=[
                WorkflowLimitView(
                    workflow=w["workflow_path"],
                    ram_mb=w.get("ram_mb"),
                    cpus=w.get("cpus"),
                    updated_at=w["updated_at"],
                )
                for w in self.db.list_workflow_resource_limits(repo_row["id"])
            ],
            server=ServerLimitsView(
                enforced=s.budgets_enabled,
                ram_budget_mb=s.ram_budget_mb,
                cpu_budget=s.cpu_budget,
                default_run_ram_mb=s.default_run_ram_mb if s.budgets_enabled else None,
                default_run_cpus=s.default_run_cpus if s.budgets_enabled else None,
            ),
        )

    def get_resource_limits(self, principal: Principal, repo_name: str) -> ResourceLimitsView:
        name = (repo_name or "").strip()
        self._require_role(
            principal, ("admin", "operator", "viewer"), action="repos.limits.get", repo_name=name
        )
        repo_row = self.db.get_repo_by_name(name)
        if not repo_row:
            self._audit(principal, "repos.limits.get", "not_found:repo", repo_name=name)
            raise NotFoundError(f"Repository '{name}' not found")
        self._audit(principal, "repos.limits.get", "ok", repo_name=name)
        return self.resource_limits_view(repo_row)

    def set_resource_limits(
        self,
        principal: Principal,
        repo_name: str,
        req: SetResourceLimitsRequest,
    ) -> ResourceLimitsView:
        """Set or clear a repository's default limits, or one workflow's limits.

        Both values are replaced: a missing or null value clears that limit. Clearing both
        values of a workflow removes its entry, so it falls back to the repository's defaults.
        """
        name = (repo_name or "").strip()
        self._require_role(
            principal, ("admin", "operator"), action="repos.limits.set", repo_name=name
        )
        repo_row = self.db.get_repo_by_name(name)
        if not repo_row:
            self._audit(principal, "repos.limits.set", "not_found:repo", repo_name=name)
            raise NotFoundError(f"Repository '{name}' not found")
        try:
            clean_ram, clean_cpus = self._validate_optional_resource_limits(req.ram_mb, req.cpus)
            self._check_limits_fit_budget(clean_ram, clean_cpus)
            workflow = (req.workflow or "").strip()
            if workflow:
                norm_wf = validate_relative_workspace_path(workflow)
                if clean_ram is None and clean_cpus is None:
                    self.db.delete_workflow_resource_limit(repo_row["id"], norm_wf)
                else:
                    self.set_workflow_resource_limit_admin(
                        repo_row["id"], norm_wf, ram_mb=clean_ram, cpus=clean_cpus
                    )
            else:
                self.db.set_repo_resource_limits(
                    repo_row["id"], default_ram_mb=clean_ram, default_cpus=clean_cpus
                )
        except ValidationApiError as exc:
            self._audit(
                principal, "repos.limits.set", f"invalid_request:{exc.detail}", repo_name=name
            )
            raise
        self._audit(principal, "repos.limits.set", "ok", repo_name=name)
        refreshed = self.db.get_repo_by_id(repo_row["id"]) or repo_row
        return self.resource_limits_view(refreshed)

    # ---- Log retention (admin UI only) ----

    @staticmethod
    def _log_cutoff_iso(days: int) -> str:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        return cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def log_retention_summary_admin(self) -> dict[str, Any]:
        """Log storage now, and what each "older than" choice would clear."""
        return {
            "total": self.db.run_log_stats(),
            "choices": [
                {"days": days, **self.db.run_log_stats(self._log_cutoff_iso(days))}
                for days in LOG_RETENTION_CHOICES_DAYS
            ],
        }

    def clear_logs_older_than_admin(self, days: int) -> dict[str, int]:
        """Clear step log text of finished runs older than ``days``, then compact the DB.

        Run rows, statuses and step results stay so history and agent status
        lookups keep working; only the log text is replaced with a short note.
        """
        if not 1 <= days <= MAX_LOG_RETENTION_DAYS:
            raise ValidationApiError(
                f"Days must be between 1 and {MAX_LOG_RETENTION_DAYS}"
            )
        cleared_on = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        marker = (
            f"{LOG_CLEARED_PREFIX} on {cleared_on}: logs older than {days} days were removed.]\n"
        )
        stats = self.db.clear_run_logs_older_than(self._log_cutoff_iso(days), marker)
        if stats["runs"]:
            self.db.vacuum()
        return stats

    @staticmethod
    def _validate_secrets_dict(secrets_dict: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for k, v in secrets_dict.items():
            key = k.strip()
            if not key:
                continue
            if not SECRET_KEY_RE.match(key):
                raise ValidationApiError(
                    f"Invalid secret name '{key}': must match ^[A-Za-z_][A-Za-z0-9_]*$"
                )
            cleaned[key] = v
        return cleaned

    def _serialize_repo_public(self, row: dict[str, Any]) -> RepoPublicView:
        # Never return encrypted_credential, encrypted_secrets, or secret values!
        return RepoPublicView(
            name=row["name"],
            git_url=row["git_url"],
            credential_type=row["credential_type"],
            has_credential=bool(row["encrypted_credential"])
            or row["credential_type"] == "global",
            default_image=row["default_image"],
            timeout_seconds=row["timeout_seconds"],
            allow_dind=bool(self.settings.allow_dind_jobs and row.get("allow_dind")),
            default_ram_mb=row.get("default_ram_mb"),
            default_cpus=row.get("default_cpus"),
            reuse_max_age_hours=int(row.get("reuse_max_age_hours") or 0),
            max_active_runs=row.get("max_active_runs"),
            queue_priority=int(row.get("queue_priority") or 0),
            cancel_outdated_branches=bool(row.get("cancel_outdated_branches")),
            default_branch=row.get("default_branch") or None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ---- Global Git Credential (one per account, reused by every repo) ----

    def get_global_git_credential_status(self) -> dict[str, Any]:
        row = self.db.get_global_git_credential()
        return {
            "configured": row["git_credential_type"] != "none",
            "type": row["git_credential_type"],
            "updated_at": row.get("updated_at"),
        }

    def set_global_git_credential_admin(
        self, *, credential_type: str, credential_value: str
    ) -> dict[str, Any]:
        if credential_type not in ("none", "token", "deploy_key"):
            raise ValidationApiError("credential_type must be none, token or deploy_key")
        value = (credential_value or "").strip()
        if credential_type == "none":
            stored = ""
        elif not value:
            # Blank value with a type set means "keep the credential I already saved".
            existing = self.db.get_global_git_credential()
            if not existing.get("encrypted_git_credential"):
                raise ValidationApiError(
                    "Credential value is required the first time you connect a Git account"
                )
            stored = existing["encrypted_git_credential"]
            credential_type = existing["git_credential_type"]
        else:
            stored = self.secret_box.encrypt_str(value)
        self.db.set_global_git_credential(
            git_credential_type=credential_type,
            encrypted_git_credential=stored,
        )
        return self.get_global_git_credential_status()

    # ---- Operator/Admin: Repository registration over API & MCP ----

    GLOBAL_CREDENTIAL_HOSTS = (
        "github.com",
        "gitlab.com",
        "bitbucket.org",
        "codeberg.org",
        "gitea.com",
    )

    def _validate_repo_git_url_for_agent(self, git_url: str) -> str:
        """Stricter than the UI path: an agent-registered URL must point at a known forge."""
        clean = self._validate_git_url(git_url)
        if self.settings.allow_local_repos and (
            clean.startswith("/") or clean.startswith("file://")
        ):
            return clean
        host = ""
        if clean.startswith("git@"):
            host = clean[4:].split(":", 1)[0].lower()
        elif clean.startswith("ssh://"):
            host = (urlparse(clean).hostname or "").lower()
        else:
            host = (urlparse(clean).hostname or "").lower()
        if not host:
            raise ValidationApiError("git_url must include a host name")
        allowed = list(self.GLOBAL_CREDENTIAL_HOSTS)
        if host not in allowed:
            raise ValidationApiError(
                f"Agent-registered repositories must be on a known forge "
                f"({', '.join(allowed)}); register '{host}' in the UI if you trust it."
            )
        return clean

    def register_repo(
        self, principal: Principal, req: "RegisterRepoRequest"
    ) -> RepoPublicView:
        repo_name = req.name.strip()
        self._require_role(
            principal,
            ("admin", "operator"),
            action="repos.register",
            repo_name=repo_name,
        )
        try:
            git_url = self._validate_repo_git_url_for_agent(req.git_url)
            credential_type = req.credential_type
            credential_value = (req.credential_value or "").strip()
            if credential_type in ("token", "deploy_key") and not credential_value:
                raise ValidationApiError(
                    "credential_value is required when credential_type is token or deploy_key"
                )
            existing = self.db.get_repo_by_name(repo_name)
            if existing is None and self.db.list_repos():
                duplicate = next(
                    (
                        r
                        for r in self.db.list_repos()
                        if r["git_url"].rstrip("/").lower() == git_url.rstrip("/").lower()
                    ),
                    None,
                )
                if duplicate is not None:
                    raise ValidationApiError(
                        f"Repository URL is already registered as '{duplicate['name']}'"
                    )
            if existing is not None:
                if (
                    existing["git_url"].rstrip("/").lower()
                    != git_url.rstrip("/").lower()
                ):
                    raise ValidationApiError(
                        f"Repository '{repo_name}' already exists with a different git_url"
                    )
                row = existing
            else:
                row = self.create_repo_admin(
                    name=repo_name,
                    git_url=git_url,
                    credential_type=credential_type,
                    credential_value=credential_value,
                    default_image=req.default_image,
                    timeout_seconds=req.timeout_seconds,
                    secrets_dict=req.secrets or {},
                )
        except ValidationApiError as exc:
            self._audit(
                principal, "repos.register", f"invalid_request:{exc.detail}", repo_name=repo_name
            )
            raise

        self._audit(principal, "repos.register", "ok", repo_name=row["name"])
        return self._serialize_repo_public(row)

    # ---- Shared API / MCP Operations (Role-Enforced + Audited) ----

    def list_repos(self, principal: Principal) -> list[RepoPublicView]:
        self._require_role(
            principal, ("admin", "operator", "viewer"), action="repos.list"
        )
        rows = self.db.list_repos()
        self._audit(principal, "repos.list", "ok")
        return [self._serialize_repo_public(r) for r in rows]

    def _resolve_run_limits(
        self,
        *,
        repo_row: dict[str, Any],
        workflow_path: str | None,
        req_ram_mb: int | None,
        req_cpus: float | None,
    ) -> tuple[int | None, str | None, float | None, str | None]:
        """Resolve (ram_mb, ram_source, cpus, cpu_source) with precedence request -> workflow -> repo -> default."""
        clean_req_ram, clean_req_cpus = self._validate_optional_resource_limits(
            req_ram_mb, req_cpus
        )
        wf_row = (
            self.db.get_workflow_resource_limit(repo_row["id"], workflow_path)
            if workflow_path
            else None
        )

        ram_mb: int | None = None
        ram_src: str | None = None
        if clean_req_ram is not None:
            ram_mb, ram_src = clean_req_ram, "request"
        elif wf_row and wf_row.get("ram_mb") is not None:
            ram_mb, ram_src = int(wf_row["ram_mb"]), "workflow"
        elif repo_row.get("default_ram_mb") is not None:
            ram_mb, ram_src = int(repo_row["default_ram_mb"]), "repo"
        elif self.settings.budgets_enabled:
            ram_mb, ram_src = int(self.settings.default_run_ram_mb), "default"

        cpus: float | None = None
        cpu_src: str | None = None
        if clean_req_cpus is not None:
            cpus, cpu_src = clean_req_cpus, "request"
        elif wf_row and wf_row.get("cpus") is not None:
            cpus, cpu_src = float(wf_row["cpus"]), "workflow"
        elif repo_row.get("default_cpus") is not None:
            cpus, cpu_src = float(repo_row["default_cpus"]), "repo"
        elif self.settings.budgets_enabled:
            cpus, cpu_src = float(self.settings.default_run_cpus), "default"

        self._validate_against_server_budget(ram_mb, cpus)

        return ram_mb, ram_src, cpus, cpu_src

    def _queued_wait_reasons(self, principal: Principal | None = None) -> dict[str, str]:
        if self.get_healthy_slots is not None:
            healthy_slots = self.get_healthy_slots()
        else:
            healthy_slots = [
                f"slot-{i}" for i in range(len(self.settings.effective_docker_hosts()))
            ]
        live_ram = (
            self.get_live_available_ram_mb()
            if self.get_live_available_ram_mb is not None
            else None
        )
        redact_private = principal is not None and principal.role not in ("admin", "operator")
        if self.queue_control.draining:
            return self._drain_wait_reasons()
        return self.db.explain_queued_runs(
            healthy_slots=healthy_slots,
            ram_budget_mb=self.settings.ram_budget_mb,
            cpu_budget=self.settings.cpu_budget,
            default_run_ram_mb=self.settings.default_run_ram_mb,
            default_run_cpus=self.settings.default_run_cpus,
            max_skip_wait_seconds=self.settings.max_skip_wait_seconds,
            live_available_ram_mb=live_ram,
            allow_dind_jobs_enabled=self.settings.allow_dind_jobs,
            redact_private_blockers=redact_private,
        )

    @staticmethod
    def _drain_wait_reasons() -> dict[str, str]:
        # Every queued run waits for the same reason; only queued runs show a reason.
        return _SameReasonForEveryRun(DRAIN_WAIT_REASON)

    # ---- Drain mode ----

    def queue_status(self, principal: Principal) -> QueueStatusView:
        self._require_role(
            principal, ("admin", "operator", "viewer"), action="queue.status"
        )
        view = self.current_queue_status()
        self._audit(principal, "queue.status", "ok")
        return view

    def current_queue_status(self) -> QueueStatusView:
        drain = self.queue_control.snapshot()
        counts = self.db.count_active_and_queued_runs()
        busy_slots = self.get_busy_slot_count() if self.get_busy_slot_count else 0
        active = max(counts["running"], busy_slots)
        return QueueStatusView(
            draining=drain["draining"],
            drain_started_at=drain["since"],
            active_runs=active,
            queued_runs=counts["queued"],
            safe_to_restart=bool(drain["draining"] and active == 0),
        )

    def set_drain_mode(self, principal: Principal, draining: bool) -> QueueStatusView:
        action = "queue.drain_on" if draining else "queue.drain_off"
        self._require_role(principal, ("admin", "operator"), action=action)
        changed = self.queue_control.set_draining(draining, by=principal.token_name)
        if changed and not draining and self.on_run_enqueued:
            self.on_run_enqueued()
        if changed and draining:
            self.run_waiters.wake_all()  # callers waiting for queued runs stop waiting
        self._audit(principal, action, "ok" if changed else "noop:unchanged")
        return self.current_queue_status()

    def trigger_run(
        self,
        principal: Principal,
        req: TriggerRunRequest,
    ) -> RunPublicView:
        repo_name = req.repo.strip()
        self._require_role(
            principal,
            ("admin", "operator"),
            action="runs.trigger",
            repo_name=repo_name,
        )

        repo_row = self.db.get_repo_by_name(repo_name)
        if not repo_row:
            self._audit(
                principal, "runs.trigger", "not_found:repo", repo_name=repo_name
            )
            raise NotFoundError(f"Repository '{repo_name}' not found")

        ref = req.ref.strip()
        if not ref or ref.startswith("-") or "\x00" in ref:
            self._audit(
                principal, "runs.trigger", "invalid_request:ref", repo_name=repo_name
            )
            raise ValidationApiError("Invalid git ref or commit SHA")
        ref_reason = unsafe_ref_reason(ref)
        if ref_reason:
            self._audit(
                principal, "runs.trigger", "invalid_request:ref", repo_name=repo_name
            )
            raise ValidationApiError(f"Invalid git ref: {ref_reason}")
        fork_reason = github_store.fork_ref_reason(self.db, int(repo_row["id"]), ref)
        if fork_reason:
            # It would run fork code as trusted code, with secrets (ACT-3).
            self._audit(
                principal, "runs.trigger", "denied:fork_pull_request", repo_name=repo_name
            )
            raise ValidationApiError(
                f"{fork_reason}: fork pull request code only runs after an admin approves "
                "the commit on the GitHub page. Use a branch name or commit SHA instead."
            )

        try:
            workflow_path = (
                validate_relative_workspace_path(req.workflow)
                if req.workflow and req.workflow.strip()
                else None
            )
            event_name: str | None = None
            if req.event and req.event.strip():
                ev = req.event.strip()
                if not EVENT_NAME_RE.match(ev):
                    raise ValidationApiError(f"Invalid event name: {ev}")
                event_name = ev

            normalized_overlay: dict[str, str] = {}
            if req.overlay:
                if len(req.overlay) > MAX_OVERLAY_FILES:
                    raise ValidationApiError(
                        f"Overlay cannot exceed {MAX_OVERLAY_FILES} files"
                    )
                total_overlay_bytes = 0
                for raw_path, content in req.overlay.items():
                    norm_path = validate_relative_workspace_path(raw_path)
                    encoded_len = len(content.encode("utf-8"))
                    if encoded_len > MAX_OVERLAY_FILE_BYTES:
                        raise ValidationApiError(
                            f"Overlay file '{norm_path}' exceeds maximum size of {MAX_OVERLAY_FILE_BYTES} bytes"
                        )
                    total_overlay_bytes += encoded_len
                    if total_overlay_bytes > MAX_OVERLAY_TOTAL_BYTES:
                        raise ValidationApiError(
                            f"Total overlay size cannot exceed {MAX_OVERLAY_TOTAL_BYTES} bytes"
                        )
                    normalized_overlay[norm_path] = content

            replacement_wf = (
                req.replacement_workflow
                if req.replacement_workflow and req.replacement_workflow.strip()
                else None
            )
            if (
                replacement_wf
                and len(replacement_wf.encode("utf-8")) > MAX_REPLACEMENT_WORKFLOW_BYTES
            ):
                raise ValidationApiError(
                    f"replacement_workflow cannot exceed {MAX_REPLACEMENT_WORKFLOW_BYTES} bytes"
                )
            callback_url = validate_callback_url(
                req.callback_url,
                allow_loopback=self.settings.allow_loopback_callbacks,
            )
            run_group: str | None = None
            if req.group and req.group.strip():
                grp = req.group.strip()
                if not GROUP_NAME_RE.match(grp):
                    raise ValidationApiError(
                        "group must start with an alphanumeric character and use only "
                        "letters, digits, '.', '_', ':', '/', or '-'"
                    )
                run_group = grp
            job_filter = validate_job_id(req.job)
            run_group, cancel_outdated, may_cancel, merge_identical = self._branch_queue_rules(
                repo_row,
                req,
                ref,
                run_group,
                workflow_path=workflow_path,
                event_name=event_name,
                has_replacement_workflow=bool(replacement_wf),
                job_filter=job_filter,
                has_overlay=bool(normalized_overlay),
                is_private=bool(req.private),
            )
            if cancel_outdated and not run_group:
                raise ValidationApiError("cancel_outdated requires a non-empty group")
            if cancel_outdated:
                may_cancel = self._never_cancel_pr_runs(may_cancel)
            resolved_ram_mb, ram_limit_source, resolved_cpus, cpu_limit_source = (
                self._resolve_run_limits(
                    repo_row=repo_row,
                    workflow_path=None if replacement_wf else workflow_path,
                    req_ram_mb=req.ram_mb,
                    req_cpus=req.cpus,
                )
            )
        except ValidationApiError as exc:
            self._audit(
                principal,
                "runs.trigger",
                f"invalid_request:{exc.detail}",
                repo_name=repo_name,
            )
            raise

        payload_obj: dict[str, Any] = {}
        if normalized_overlay:
            payload_obj["overlay"] = normalized_overlay
        if replacement_wf:
            payload_obj["replacement_workflow"] = replacement_wf

        encrypted_payload = (
            self.secret_box.encrypt_str(json.dumps(payload_obj))
            if payload_obj
            else ""
        )

        effective_allow_dind = bool(
            self.settings.allow_dind_jobs and repo_row.get("allow_dind")
        )
        run_row, replaced_runs = self.db.create_run_and_cancel_outdated(
            repo_id=repo_row["id"],
            repo_name=repo_row["name"],
            requested_ref=ref,
            workflow_path=workflow_path,
            event_name=event_name,
            is_private=bool(req.private),
            has_overlay=bool(normalized_overlay),
            has_replacement_workflow=bool(replacement_wf),
            encrypted_payload=encrypted_payload,
            callback_url=callback_url,
            triggered_by=principal.token_name,
            run_group=run_group,
            cancel_outdated=cancel_outdated,
            may_cancel=may_cancel,
            merge_identical=merge_identical,
            requested_ram_mb=resolved_ram_mb,
            requested_cpus=resolved_cpus,
            ram_limit_source=ram_limit_source,
            cpu_limit_source=cpu_limit_source,
            allow_dind=effective_allow_dind,
            job_filter=job_filter,
            skip_reuse=not req.reuse,
            token_id=principal.token_id,
        )

        if run_row.get("merged_into_existing"):
            return self._merged_run_view(principal, repo_row, run_row)

        self._audit(
            principal,
            "runs.trigger",
            "ok",
            repo_name=repo_row["name"],
            run_id=run_row["id"],
        )

        for old_run in replaced_runs:
            self._audit(
                principal,
                "runs.cancel_outdated",
                f"replaced_by:{run_row['id']}",
                repo_name=repo_row["name"],
                run_id=old_run["id"],
            )
            self.run_waiters.notify(old_run["id"])
            if old_run["status"] == "running" and self.on_run_cancel_requested:
                self.on_run_cancel_requested(old_run["id"])
            elif (
                old_run["status"] == "cancelled"
                and old_run.get("callback_url")
                and self.on_run_cancelled_immediately
            ):
                self.on_run_cancelled_immediately(
                    old_run["callback_url"], old_run["id"], "cancelled"
                )

        if self.on_run_enqueued:
            self.on_run_enqueued()

        masker = self.build_masker_for_repo(repo_row)
        resources_row = self.db.get_run_resources(run_row["id"])
        wait_reasons = self._queued_wait_reasons(principal)
        return self._serialize_run(
            run_row,
            principal,
            masker,
            resources_row,
            wait_reason=wait_reasons.get(run_row["id"]),
        )

    def _branch_queue_rules(
        self,
        repo_row: dict[str, Any],
        req: TriggerRunRequest,
        ref: str,
        run_group: str | None,
        *,
        workflow_path: str | None,
        event_name: str | None,
        has_replacement_workflow: bool,
        job_filter: str | None = None,
        has_overlay: bool = False,
        is_private: bool = False,
    ) -> tuple[str | None, bool, Callable[[dict[str, Any]], bool] | None, bool]:
        """Apply the repository's "cancel outdated branch runs" setting to a new run.

        Returns (group, cancel_outdated, which older runs may be cancelled, merge identical
        queued runs). A request turns it off with cancel_outdated false or an empty group.
        """
        requested = req.model_fields_set
        cancel = bool(req.cancel_outdated)
        turned_off = ("cancel_outdated" in requested and not req.cancel_outdated) or (
            "group" in requested and run_group is None
        )
        if not repo_row.get("cancel_outdated_branches") or turned_off:
            return run_group, cancel, None, False

        default_branch = str(repo_row.get("default_branch") or "")
        branch = outdated_branch_name(ref, default_branch)
        if branch is None:
            # HEAD, the default branch, tags and commits: never cancel by default.
            return run_group, cancel, None, True

        group_defaulted = run_group is None
        if group_defaulted:
            run_group = default_branch_group(branch)
        if "cancel_outdated" in requested and not group_defaulted:
            return run_group, True, None, True  # the request asked for exactly this

        def may_cancel(old: dict[str, Any]) -> bool:
            old_branch = outdated_branch_name(old.get("requested_ref"), default_branch)
            if old_branch is None:
                return False  # never cancel runs that may deploy
            # Runs with overlay files or a replacement workflow test something else than the
            # branch, and a private run mustn't be replaced by (or show) a public one.
            if (
                has_overlay
                or has_replacement_workflow
                or old.get("has_overlay")
                or old.get("has_replacement_workflow")
                or bool(old.get("is_private")) != is_private
            ):
                return False
            if not group_defaulted:
                return True
            return (
                old_branch == branch
                and old.get("workflow_path") == workflow_path
                and old.get("event_name") == event_name
                and bool(old.get("has_replacement_workflow")) == has_replacement_workflow
                # A run of one job (ACT-26) only replaces runs of that same job; a full run
                # replaces both.
                and (job_filter is None or old.get("job_filter") == job_filter)
            )

        return run_group, True, may_cancel, True

    def _never_cancel_pr_runs(
        self, may_cancel: Callable[[dict[str, Any]], bool] | None
    ) -> Callable[[dict[str, Any]], bool]:
        """Runs the GitHub integration started for a pull request (ACT-2) are only replaced by
        that pull request's newer commits, even if a request uses the same group."""

        def allowed(old: dict[str, Any]) -> bool:
            if github_store.pr_commit_for_run_or_original(self.db, old["id"]) is not None:
                return False
            return may_cancel is None or may_cancel(old)

        return allowed

    def _merged_run_view(
        self, principal: Principal, repo_row: dict[str, Any], run_row: dict[str, Any]
    ) -> RunPublicView:
        self._audit(
            principal,
            "runs.trigger",
            "noop:merged_into_existing",
            repo_name=repo_row["name"],
            run_id=run_row["id"],
        )
        view = self._serialize_run(
            run_row,
            principal,
            self.build_masker_for_repo(repo_row),
            self.db.get_run_resources(run_row["id"]),
            wait_reason=self._queued_wait_reasons(principal).get(run_row["id"]),
        )
        return view.model_copy(update={"merged_into_existing": True})

    def _serialize_run(
        self,
        row: dict[str, Any],
        principal: Principal,
        masker: SecretMasker,
        resources_row: dict[str, Any] | None = None,
        wait_reason: str | None = None,
    ) -> RunPublicView:
        is_private = bool(row["is_private"])
        can_inspect_private = principal.role in ("admin", "operator")
        redact_private = is_private and not can_inspect_private

        overlay_files: list[str] | None = None
        has_overlay: bool | None = bool(row["has_overlay"])
        has_replacement_wf: bool | None = bool(row["has_replacement_workflow"])
        error_msg: str | None = masker.mask(row["error_message"]) if row["error_message"] else None
        workflow_shown: str | None = row["workflow_path"]
        triggered_by_shown: str | None = row["triggered_by"]
        group_shown: str | None = (
            masker.mask(row["run_group"]) if row.get("run_group") else None
        )
        replaced_by_shown: str | None = row.get("replaced_by_run_id")
        job_shown: str | None = row.get("job_filter")
        reused_from_shown: str | None = row.get("reused_from_run_id")
        rerun_of_shown: str | None = row.get("rerun_of_run_id")
        wait_reason_shown: str | None = (
            masker.mask(wait_reason)
            if (wait_reason and row["status"] == "queued")
            else None
        )

        if redact_private:
            # Viewers get status & basic run coordinates ONLY; no private overlay/error/resource details
            has_overlay = None
            has_replacement_wf = None
            overlay_files = None
            error_msg = None
            workflow_shown = None
            triggered_by_shown = None
            group_shown = None
            replaced_by_shown = None
            wait_reason_shown = None
            job_shown = None
            reused_from_shown = None
            rerun_of_shown = None
        elif can_inspect_private and row["encrypted_payload"]:
            try:
                payload = json.loads(self.secret_box.decrypt_str(row["encrypted_payload"]))
                if isinstance(payload.get("overlay"), dict):
                    overlay_files = sorted(
                        masker.mask(k) for k in payload["overlay"].keys()
                    )
            except Exception:
                overlay_files = []

        queue_secs = (
            resources_row["queue_seconds"]
            if resources_row and resources_row.get("queue_seconds") is not None
            else compute_duration_seconds(row["created_at"], row["started_at"])
        )
        duration_secs = compute_duration_seconds(row["started_at"], row["finished_at"])

        resources_view: RunResourceMetricsView | None = None
        if resources_row is not None and not redact_private:
            source = str(resources_row.get("measurement_source") or "sampled_docker_stats")
            resources_view = RunResourceMetricsView(
                slot_id=resources_row.get("slot_id"),
                queue_seconds=queue_secs,
                run_seconds=(
                    resources_row["run_seconds"]
                    if resources_row.get("run_seconds") is not None
                    else duration_secs
                ),
                peak_ram_bytes=resources_row.get("peak_ram_bytes"),
                peak_cpu_percent=resources_row.get("peak_cpu_percent"),
                cpu_seconds=resources_row.get("cpu_seconds"),
                sample_count=int(resources_row.get("sample_count") or 0),
                measurement_source=source,
                sampled=source.startswith("sampled"),
                oom_killed=bool(resources_row.get("oom_killed")),
                requested_ram_mb=resources_row.get("requested_ram_mb"),
                requested_cpus=resources_row.get("requested_cpus"),
                ram_limit_source=resources_row.get("ram_limit_source"),
                cpu_limit_source=resources_row.get("cpu_limit_source"),
                sampled_peak_ram_bytes=resources_row.get("sampled_peak_ram_bytes"),
            )

        return RunPublicView(
            id=row["id"],
            repo=row["repo_name"],
            ref=masker.mask(row["requested_ref"]),
            commit_sha=row["commit_sha"],
            workflow=masker.mask(workflow_shown) if workflow_shown else None,
            event=row["event_name"],
            private=is_private,
            has_overlay=has_overlay,
            has_replacement_workflow=has_replacement_wf,
            overlay_files=overlay_files,
            status=row["status"],
            exit_code=row["exit_code"],
            error_message=error_msg,
            wait_reason=wait_reason_shown,
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            queue_seconds=queue_secs,
            duration_seconds=duration_secs,
            triggered_by=triggered_by_shown,
            group=group_shown,
            replaced_by_run_id=replaced_by_shown,
            resources=resources_view,
            job=masker.mask(job_shown) if job_shown else None,
            partial=bool(row.get("job_filter")),
            reused=bool(row.get("reused_from_run_id")),
            reused_from_run_id=reused_from_shown,
            rerun_of_run_id=rerun_of_shown,
            partial_reason=rerun_failed.partial_reason(rerun_of_shown),
            schedule_id=row.get("schedule_id"),
        )

    def list_runs(
        self,
        principal: Principal,
        *,
        repo: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[RunPublicView]:
        clean_repo = repo.strip() if repo and repo.strip() else None
        clean_status = status.strip() if status and status.strip() else None
        self._require_role(
            principal,
            ("admin", "operator", "viewer"),
            action="runs.list",
            repo_name=clean_repo,
        )
        if clean_status and clean_status not in VALID_RUN_STATUSES:
            self._audit(
                principal,
                "runs.list",
                f"invalid_request:status={clean_status}",
                repo_name=clean_repo,
            )
            raise ValidationApiError(f"Invalid status filter: {clean_status}")

        rows = self.db.list_runs(
            repo_name=clean_repo,
            status=clean_status,
            limit=limit,
        )
        resources_map = self.db.get_run_resources_map([r["id"] for r in rows])
        wait_reasons = (
            self._queued_wait_reasons(principal)
            if any(r["status"] == "queued" for r in rows)
            else {}
        )
        masker = self.build_global_masker()
        self._audit(principal, "runs.list", "ok", repo_name=clean_repo)
        return [
            self._serialize_run(
                r,
                principal,
                masker,
                resources_map.get(r["id"]),
                wait_reason=wait_reasons.get(r["id"]),
            )
            for r in rows
        ]

    def get_run_status(self, principal: Principal, run_id: str) -> RunPublicView:
        self._require_role(
            principal,
            ("admin", "operator", "viewer"),
            action="runs.get",
            run_id=run_id,
        )
        row = self.db.get_run(run_id)
        if not row:
            self._audit(principal, "runs.get", "not_found", run_id=run_id)
            raise NotFoundError(f"Run '{run_id}' not found")

        repo_row = self.db.get_repo_by_id(row["repo_id"])
        masker = self.build_masker_for_repo(repo_row)
        resources_row = self.db.get_run_resources(row["id"])
        wait_reason = (
            self._queued_wait_reasons(principal).get(row["id"])
            if row["status"] == "queued"
            else None
        )
        self._audit(
            principal,
            "runs.get",
            "ok",
            repo_name=row["repo_name"],
            run_id=row["id"],
        )
        view = self._serialize_run(
            row, principal, masker, resources_row, wait_reason=wait_reason
        )
        if view.resources is not None:
            view.resources.containers = self._container_peak_views(row["id"], masker)
        if not (row["is_private"] and principal.role == "viewer"):
            links = rerun_failed.rerun_links(self, row["id"])
            for link in links:
                link.job = masker.mask(link.job) if link.job else None
            view.reruns = links or None
        return view

    def _container_peak_views(
        self, run_id: str, masker: SecretMasker
    ) -> list[ContainerPeakView]:
        return [
            ContainerPeakView(
                name=masker.mask(c["name"] or c["container_id"][:12]),
                image=masker.mask(c["image"] or ""),
                peak_ram_bytes=int(c["peak_ram_bytes"] or 0),
                peak_cpu_percent=float(c["peak_cpu_percent"] or 0.0),
            )
            for c in self.db.list_run_container_peaks(run_id)
        ]

    def get_run_logs(self, principal: Principal, run_id: str) -> RunLogsResponse:
        return self.read_run_logs(principal, run_id).logs

    def read_run_logs(self, principal: Principal, run_id: str) -> RunLogsRead:
        """``get_run_logs``, plus the stored steps and masker it used (for live log cursors)."""
        self._require_role(
            principal,
            ("admin", "operator", "viewer"),
            action="runs.logs",
            run_id=run_id,
        )
        row = self.db.get_run(run_id)
        if not row:
            self._audit(principal, "runs.logs", "not_found", run_id=run_id)
            raise NotFoundError(f"Run '{run_id}' not found")

        if row["is_private"] and principal.role == "viewer":
            self._audit(
                principal,
                "runs.logs",
                "denied:private_run",
                repo_name=row["repo_name"],
                run_id=row["id"],
            )
            raise ForbiddenError("Viewer tokens cannot read logs of private runs")

        repo_row = self.db.get_repo_by_id(row["repo_id"])
        masker = self.build_masker_for_repo(repo_row)
        steps = self.db.list_run_steps(run_id)

        jobs_map: dict[str, JobLogGroupView] = {}
        jobs_order: list[JobLogGroupView] = []
        raw_chunks: list[str] = []

        for s in steps:
            jid = s["job_id"]
            jname = masker.mask(s["job_name"])
            if jid not in jobs_map:
                grp = JobLogGroupView(
                    job_id=jid,
                    job_name=jname,
                    status="passed",
                    steps=[],
                )
                jobs_map[jid] = grp
                jobs_order.append(grp)

            masked_log = masker.mask(s["log_text"])
            step_view = StepLogView(
                job_id=jid,
                job_name=jname,
                step_id=s["step_id"],
                step_name=masker.mask(s["step_name"]),
                stage=s["stage"],
                status=s["status"],
                exit_code=s["exit_code"],
                started_at=s["started_at"],
                finished_at=s["finished_at"],
                duration_seconds=compute_duration_seconds(s["started_at"], s["finished_at"]),
                log=masked_log,
            )
            jobs_map[jid].steps.append(step_view)
            if masked_log:
                raw_chunks.append(f"=== [{jname} / {step_view.step_name}] ===\n{masked_log}")

        for grp in jobs_order:
            grp.status = job_status([st.status for st in grp.steps])

        self._audit(
            principal,
            "runs.logs",
            "ok",
            repo_name=row["repo_name"],
            run_id=row["id"],
        )
        logs = RunLogsResponse(
            run_id=row["id"],
            repo=row["repo_name"],
            status=row["status"],
            private=bool(row["is_private"]),
            jobs=jobs_order,
            raw_log="\n".join(raw_chunks),
            partial=bool(row.get("job_filter")),
        )
        return RunLogsRead(logs=logs, run=row, stored_steps=steps, masker=masker)

    async def wait_for_run(
        self,
        principal: Principal,
        run_id: str,
        timeout_seconds: Any = None,
        *,
        disconnected: Callable[[], Any] | None = None,
    ) -> RunWaitResult:
        """Wait until a run finishes or the time limit passes, then return a short result.

        Needs the same role as reading the run. Holds no thread while waiting.
        """
        self._require_role(
            principal,
            ("admin", "operator", "viewer"),
            action="runs.wait",
            run_id=run_id,
        )
        try:
            seconds, clamped = self.run_waiters.clamp(timeout_seconds)
        except ApiError:
            self._audit(principal, "runs.wait", "invalid_request:timeout", run_id=run_id)
            raise
        row = self.db.get_run(run_id)
        ended: run_wait.WaitEnded = "finished"
        waited = 0.0
        if row is not None:
            row, ended, waited = await self.run_waiters.wait(
                row,
                key=run_wait.waiter_key(principal.token_id, principal.source),
                seconds=seconds,
                read_run=self.db.get_run,
                draining=lambda: self.queue_control.draining,
                disconnected=disconnected,
            )
        if row is None:
            self._audit(principal, "runs.wait", "not_found", run_id=run_id)
            raise NotFoundError(f"Run '{run_id}' not found")

        result = self._run_wait_result(
            principal,
            row,
            wait_ended=ended,
            timed_out=ended == "timeout",
            waited_seconds=waited,
            timeout_seconds=seconds,
            timeout_clamped=clamped,
            hint=run_wait.HINTS.get(ended),
        )
        self._audit(
            principal,
            "runs.wait",
            "ok" if ended == "finished" else f"ok:{ended}",
            repo_name=row["repo_name"],
            run_id=row["id"],
        )
        return result

    def _run_wait_result(
        self, principal: Principal, row: dict[str, Any], **wait_fields: Any
    ) -> RunWaitResult:
        masker = self.build_masker_for_repo(self.db.get_repo_by_id(row["repo_id"]))
        wait_reason = (
            self._queued_wait_reasons(principal).get(row["id"])
            if row["status"] == "queued"
            else None
        )
        view = self._serialize_run(
            row, principal, masker, self.db.get_run_resources(row["id"]), wait_reason=wait_reason
        )
        failed_jobs = None
        reruns = None
        # Step names come from the workflow, so viewers can't see them for private runs (like logs).
        if not (view.private and principal.role == "viewer"):
            failed_jobs = run_wait.group_failed_steps(
                run_wait.failed_steps(
                    self.db, row["id"], timed_out=row["status"] == "timed_out"
                ),
                masker.mask,
            )
            # Reruns of failed jobs (ACT-37), so a caller knows which runs to wait for next.
            reruns = rerun_failed.rerun_links(self, row["id"]) or None
            for link in reruns or ():
                link.job = masker.mask(link.job) if link.job else None
        finished = view.status in run_wait.TERMINAL_STATUSES
        if wait_fields.get("hint") is None and finished:
            if view.partial:
                wait_fields["hint"] = run_wait.PARTIAL_HINT
            elif reruns:
                wait_fields["hint"] = run_wait.RERUNS_HINT
        return RunWaitResult(
            run_id=view.id,
            repo=view.repo,
            status=view.status,
            finished=finished,
            conclusion=view.status if finished else None,
            exit_code=view.exit_code,
            error_message=view.error_message,
            wait_reason=view.wait_reason,
            queue_seconds=view.queue_seconds,
            duration_seconds=view.duration_seconds,
            failed_jobs=failed_jobs,
            partial=view.partial,
            job=view.job,
            rerun_of_run_id=view.rerun_of_run_id,
            partial_reason=view.partial_reason,
            reruns=reruns,
            **wait_fields,
        )

    def get_run_failures(self, principal: Principal, run_id: str) -> RunFailuresResponse:
        """A run's failed tests and failed-step excerpts. Same access rules as its logs."""
        self._require_role(
            principal,
            ("admin", "operator", "viewer"),
            action="runs.failures",
            run_id=run_id,
        )
        row = self.db.get_run(run_id)
        if not row:
            self._audit(principal, "runs.failures", "not_found", run_id=run_id)
            raise NotFoundError(f"Run '{run_id}' not found")
        if row["is_private"] and principal.role == "viewer":
            self._audit(
                principal,
                "runs.failures",
                "denied:private_run",
                repo_name=row["repo_name"],
                run_id=row["id"],
            )
            raise ForbiddenError("Viewer tokens cannot read logs of private runs")

        masker = self.build_masker_for_repo(self.db.get_repo_by_id(row["repo_id"]))
        # A finished run's summary is built once, then kept until its logs, artifacts or
        # secrets change: building it reads every log, in the shared pool that reads logs.
        cache_key = None
        if row["status"] in TERMINAL_RUN_STATUSES:
            cache_key = (
                row["status"],
                row.get("finished_at"),
                self.db.run_steps_fingerprint(row["id"]),
                self.artifact_store().files_fingerprint(row["id"]),
                masker.fingerprint(),
            )
        cache = self.failures_cache()
        view = cache.get(row["id"], cache_key) if cache_key is not None else None
        if view is None:
            view = build_run_failures(
                row,
                self.db.list_run_steps(run_id),
                masker.mask,
                # Test reports the run kept as artifacts (ACT-36), read only if a step failed.
                reports=iter_artifact_reports(self.artifact_store(), row["id"]),
            )
            # An incomplete summary (the work limit ran out, e.g. on a busy server) is rebuilt
            # next time rather than kept.
            if cache_key is not None and not view.incomplete:
                cache.put(row["id"], cache_key, view)
        self._audit(
            principal,
            "runs.failures",
            "ok",
            repo_name=row["repo_name"],
            run_id=row["id"],
        )
        return view

    def failures_cache(self) -> RunFailuresCache:
        cache = getattr(self, "_failures_cache", None)
        if cache is None:
            cache = RunFailuresCache()
            self._failures_cache = cache
        return cache

    # ---- Kept run artifacts (ACT-36): the same access rules as the run's logs ----

    def artifact_store(self) -> ArtifactStore:
        store = getattr(self, "_artifact_store", None)
        if store is None:
            store = ArtifactStore.from_settings(self.settings, self.db)
            self._artifact_store = store
        return store

    def _run_for_artifacts(
        self, principal: Principal, run_id: str, action: str
    ) -> dict[str, Any]:
        self._require_role(
            principal, ("admin", "operator", "viewer"), action=action, run_id=run_id
        )
        row = self.db.get_run(run_id)
        if not row:
            self._audit(principal, action, "not_found", run_id=run_id)
            raise NotFoundError(f"Run '{run_id}' not found")
        if row["is_private"] and principal.role == "viewer":
            self._audit(
                principal,
                action,
                "denied:private_run",
                repo_name=row["repo_name"],
                run_id=row["id"],
            )
            raise ForbiddenError("Viewer tokens cannot read artifacts of private runs")
        return row

    def list_run_artifacts(self, principal: Principal, run_id: str) -> RunArtifactsView:
        row = self._run_for_artifacts(principal, run_id, "runs.artifacts")
        store = self.artifact_store()
        masker = self.build_masker_for_repo(self.db.get_repo_by_id(row["repo_id"]))
        prefix = "" if principal.source == "admin" else "/api/v1"
        kept_files = store.list_files(row["id"])
        # A file can be gone, for example after a backup was restored (backups have no
        # artifact files): don't offer a download that can't work.
        present = [f for f in kept_files if store.file_exists(f)]
        files = [
            RunArtifactFileView(
                id=f.id,
                artifact=masker.mask(f.artifact),
                path=masker.mask(f.path),
                size_bytes=f.size_bytes,
                download_url=f"{prefix}/runs/{row['id']}/artifacts/{f.id}",
            )
            for f in present
        ]
        summary = store.run_summary(row["id"]) or {}
        note = str(summary.get("note") or "")
        if len(present) < len(kept_files):
            missing = len(kept_files) - len(present)
            note = (note + " " if note else "") + (
                f"{missing} kept file(s) are no longer in the data folder."
            )
        self._audit(
            principal, "runs.artifacts", "ok", repo_name=row["repo_name"], run_id=row["id"]
        )
        return RunArtifactsView(
            run_id=row["id"],
            keeping_enabled=store.enabled,
            download_allowed=self._may_download_artifacts(principal),
            files=files,
            total_bytes=int(summary.get("total_bytes") or 0),
            truncated=bool(summary.get("truncated")),
            note=masker.mask(note),
            kept_at=summary.get("kept_at"),
            expires_at=summary.get("expires_at"),
        )

    def _may_download_artifacts(self, principal: Principal) -> bool:
        """Logs are masked, artifacts can't be (Playwright traces hold logins), so viewers
        only download them when the server allows it."""
        return principal.role != "viewer" or bool(self.settings.artifacts_viewer_download)

    def open_run_artifact(
        self, principal: Principal, run_id: str, file_id: int
    ) -> tuple[KeptFile, IO[bytes]]:
        """Check access and open one kept file. The caller closes it."""
        action = "runs.artifacts.download"
        row = self._run_for_artifacts(principal, run_id, action)
        if not self._may_download_artifacts(principal):
            self._audit(
                principal, action, "denied:viewer", repo_name=row["repo_name"], run_id=row["id"]
            )
            raise ForbiddenError(
                "Viewer tokens can list artifacts but not download them: Act-CI can't hide "
                "secrets inside artifact files. An admin can allow it with "
                "ACT_CI_ARTIFACTS_VIEWER_DOWNLOAD=1."
            )
        store = self.artifact_store()
        kept = store.get_file(row["id"], file_id)
        handle: IO[bytes] | None = None
        if kept is not None:
            try:
                handle = store.open_file(kept)
            except OSError:
                handle = None
        if kept is None or handle is None:
            self._audit(
                principal, action, "not_found", repo_name=row["repo_name"], run_id=row["id"]
            )
            raise NotFoundError("Artifact file not found")
        self._audit(principal, action, "ok", repo_name=row["repo_name"], run_id=row["id"])
        return kept, handle

    def cancel_run(self, principal: Principal, run_id: str) -> RunPublicView:
        self._require_role(
            principal,
            ("admin", "operator"),
            action="runs.cancel",
            run_id=run_id,
        )
        existing = self.db.get_run(run_id)
        if not existing:
            self._audit(principal, "runs.cancel", "not_found", run_id=run_id)
            raise NotFoundError(f"Run '{run_id}' not found")

        updated, changed = self.db.request_cancel_run(run_id)
        assert updated is not None
        if changed:
            self.run_waiters.notify(run_id)
            if (
                updated["status"] == "cancelled"
                and updated.get("callback_url")
                and self.on_run_cancelled_immediately
            ):
                self.on_run_cancelled_immediately(
                    updated["callback_url"], updated["id"], "cancelled"
                )
            if self.on_run_cancel_requested:
                self.on_run_cancel_requested(run_id)

        repo_row = self.db.get_repo_by_id(updated["repo_id"])
        masker = self.build_masker_for_repo(repo_row)
        self._audit(
            principal,
            "runs.cancel",
            "ok" if changed else "noop:already_terminal",
            repo_name=updated["repo_name"],
            run_id=updated["id"],
        )
        return self._serialize_run(
            updated, principal, masker, self.db.get_run_resources(updated["id"])
        )

    def run_again(self, principal: Principal, run_id: str) -> RunPublicView:
        """Queue the same run again at the same commit, and never reuse a result for it."""
        self._require_role(
            principal, ("admin", "operator"), action="runs.run_again", run_id=run_id
        )
        row = self.db.get_run(run_id)
        if not row:
            self._audit(principal, "runs.run_again", "not_found", run_id=run_id)
            raise NotFoundError(f"Run '{run_id}' not found")
        repo_row = self.db.get_repo_by_id(row["repo_id"])
        if not repo_row:
            raise NotFoundError(f"Repository for run '{run_id}' no longer exists")
        pr_commit = github_store.pr_commit_for_run_or_original(self.db, run_id)
        if pr_commit and pr_commit["is_fork"]:
            # A copy wouldn't be linked to the approved commit, so it would run fork code as
            # trusted code, with secrets (ACT-3).
            self._audit(
                principal, "runs.run_again", "denied:fork_pull_request",
                repo_name=repo_row["name"], run_id=run_id,
            )
            raise ValidationApiError(
                "Fork pull request runs can't be run again: each run needs an admin to approve "
                "its commit on the GitHub page"
            )
        resources_row = self.db.get_run_resources(run_id) or {}
        req_ram = (
            resources_row.get("requested_ram_mb")
            if resources_row.get("ram_limit_source") == "request"
            else None
        )
        req_cpus = (
            resources_row.get("requested_cpus")
            if resources_row.get("cpu_limit_source") == "request"
            else None
        )
        try:
            ram_mb, ram_src, cpus, cpu_src = self._resolve_run_limits(
                repo_row=repo_row,
                workflow_path=None if row["has_replacement_workflow"] else row["workflow_path"],
                req_ram_mb=req_ram,
                req_cpus=req_cpus,
            )
        except ValidationApiError as exc:
            self._audit(
                principal,
                "runs.run_again",
                f"invalid_request:{exc.detail}",
                repo_name=repo_row["name"],
                run_id=run_id,
            )
            raise
        new_row, _ = self.db.create_run_and_cancel_outdated(
            repo_id=repo_row["id"],
            repo_name=repo_row["name"],
            requested_ref=row["commit_sha"] or row["requested_ref"],
            workflow_path=row["workflow_path"],
            event_name=row["event_name"],
            is_private=bool(row["is_private"]),
            has_overlay=bool(row["has_overlay"]),
            has_replacement_workflow=bool(row["has_replacement_workflow"]),
            encrypted_payload=row["encrypted_payload"] or "",
            callback_url=None,
            triggered_by=principal.token_name,
            run_group=row.get("run_group"),
            requested_ram_mb=ram_mb,
            requested_cpus=cpus,
            ram_limit_source=ram_src,
            cpu_limit_source=cpu_src,
            allow_dind=bool(self.settings.allow_dind_jobs and repo_row.get("allow_dind")),
            job_filter=row.get("job_filter"),
            skip_reuse=True,
            token_id=principal.token_id,
        )
        self._audit(
            principal,
            "runs.run_again",
            f"ok:from={run_id}",
            repo_name=repo_row["name"],
            run_id=new_row["id"],
        )
        if self.on_run_enqueued:
            self.on_run_enqueued()
        return self._serialize_run(
            new_row,
            principal,
            self.build_masker_for_repo(repo_row),
            self.db.get_run_resources(new_row["id"]),
        )

    def rerun_failed_jobs(self, principal: Principal, run_id: str) -> RerunFailedJobsResponse:
        """Queue one partial run per failed job, at the same commit (ACT-37)."""
        return rerun_failed.rerun_failed_jobs(self, principal, run_id)

    def get_run_private_overlay_admin_or_operator(
        self, principal: Principal, run_id: str
    ) -> dict[str, Any]:
        """Allow admin UI (or operator) to inspect overlay filenames & replacement flag safely."""
        if principal.role not in ("admin", "operator"):
            raise ForbiddenError("Insufficient permissions")
        row = self.db.get_run(run_id)
        if not row or not row["encrypted_payload"]:
            return {}
        repo_row = self.db.get_repo_by_id(row["repo_id"])
        masker = self.build_masker_for_repo(repo_row)
        payload = json.loads(self.secret_box.decrypt_str(row["encrypted_payload"]))
        result: dict[str, Any] = {}
        if isinstance(payload.get("overlay"), dict):
            result["overlay"] = {
                masker.mask(k): masker.mask(v)
                for k, v in payload["overlay"].items()
            }
        if payload.get("replacement_workflow"):
            result["replacement_workflow"] = masker.mask(
                str(payload["replacement_workflow"])
            )
        return result
