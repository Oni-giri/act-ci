"""Pydantic models and exceptions for Act-CI."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

RoleType = Literal["operator", "viewer"]
ActorRole = Literal["admin", "operator", "viewer"]


class ApiError(Exception):
    def __init__(self, status_code: int, detail: str, audit_result: str | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.audit_result = audit_result or f"error:{status_code}"


class UnauthorizedError(ApiError):
    def __init__(self, detail: str = "Missing, invalid, or revoked bearer token") -> None:
        super().__init__(401, detail, "unauthorized")


class ForbiddenError(ApiError):
    def __init__(self, detail: str = "Insufficient permissions for this action") -> None:
        super().__init__(403, detail, "denied")


class NotFoundError(ApiError):
    def __init__(self, detail: str = "Resource not found") -> None:
        super().__init__(404, detail, "not_found")


class ValidationApiError(ApiError):
    def __init__(self, detail: str) -> None:
        super().__init__(422, detail, "invalid_request")


@dataclass(frozen=True)
class Principal:
    role: ActorRole
    token_id: int | None
    token_name: str
    source: Literal["admin", "api", "mcp"]


class TriggerRunRequest(BaseModel):
    repo: str = Field(..., min_length=1, max_length=128)
    ref: str = Field(default="HEAD", min_length=1, max_length=256)
    workflow: str | None = Field(default=None, max_length=512)
    event: str | None = Field(default=None, max_length=64)
    overlay: dict[str, str] | None = Field(
        default=None,
        description="Map of workspace-relative file paths to UTF-8 text contents.",
    )
    replacement_workflow: str | None = Field(
        default=None,
        description="Complete YAML content replacing the repository's workflows for this run.",
    )
    private: bool = Field(default=False)
    callback_url: str | None = Field(default=None, max_length=2048)
    group: str | None = Field(
        default=None,
        max_length=128,
        description="Optional per-repository concurrency group name (e.g. 'pr-42').",
    )
    cancel_outdated: bool = Field(
        default=False,
        description=(
            "When true (requires group), cancels older queued or running runs in the same "
            "repository and group. Do not use for deployments: cancelling does not undo work "
            "already performed. Send false to turn off the repository's 'cancel outdated "
            "branch runs' setting for this run."
        ),
    )
    ram_mb: int | None = Field(
        default=None,
        ge=64,
        le=1048576,
        description="Optional RAM limit in MiB for this run (up to the server's run RAM budget).",
    )
    cpus: float | None = Field(
        default=None,
        gt=0,
        le=256,
        allow_inf_nan=False,
        description="Optional CPU core limit for this run (up to the server's CPU budget).",
    )
    job: str | None = Field(
        default=None,
        max_length=100,
        description=(
            "Optional job ID to run instead of the whole workflow (act -j). Jobs it needs "
            "also run. The run is marked partial, so its result is not a full pass."
        ),
    )
    reuse: bool = Field(
        default=True,
        description=(
            "Only matters if the repository reuses recent passing results (off by default). "
            "Set to false to always run, for example for anything that deploys."
        ),
    )


class RegisterRepoRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    git_url: str = Field(..., min_length=1, max_length=2048)
    credential_type: Literal["global", "none", "token", "deploy_key"] = Field(
        default="global",
        description="Clone credential mode. 'global' (default) uses the account-wide Git credential configured in Act-CI settings.",
    )
    credential_value: str | None = Field(
        default=None,
        max_length=16384,
        description="Optional per-repo token or SSH deploy key when credential_type is 'token' or 'deploy_key'.",
    )
    default_image: str = Field(
        default="catthehacker/ubuntu:act-22.04",
        min_length=1,
        max_length=512,
    )
    timeout_seconds: int = Field(default=1800, ge=1, le=86400)
    secrets: dict[str, str] | None = Field(
        default=None,
        description="Optional workflow secrets (KEY -> VALUE) encrypted at rest and masked in logs.",
    )


class RepoPublicView(BaseModel):
    name: str
    git_url: str
    credential_type: str
    has_credential: bool
    default_image: str
    timeout_seconds: int
    allow_dind: bool = False
    default_ram_mb: int | None = None
    default_cpus: float | None = Field(default=None, allow_inf_nan=False)
    reuse_max_age_hours: int = 0
    max_active_runs: int | None = Field(
        default=None, description="Most runs of this repository that run at once (null: no limit)."
    )
    queue_priority: int = Field(
        default=0, description="Added to the token's priority; each point is 10 minutes of waiting."
    )
    cancel_outdated_branches: bool = Field(
        default=False,
        description=(
            "A newer run on a branch replaces older queued or running runs of the same "
            "workflow on that branch, and identical queued runs are merged. Never for HEAD, "
            "main, master, default_branch, tags or commit SHAs."
        ),
    )
    default_branch: str | None = Field(
        default=None, description="Default branch protected from cancelling (main and master always are)."
    )
    created_at: str
    updated_at: str


class ContainerPeakView(BaseModel):
    name: str
    image: str = ""
    peak_ram_bytes: int = Field(
        default=0,
        description="Highest sampled RAM in use (Docker's figure, without inactive page cache).",
    )
    peak_cpu_percent: float = Field(default=0.0, allow_inf_nan=False)


class RunResourceMetricsView(BaseModel):
    slot_id: str | None = None
    queue_seconds: float | None = Field(default=None, allow_inf_nan=False)
    run_seconds: float | None = Field(default=None, allow_inf_nan=False)
    peak_ram_bytes: int | None = None
    peak_cpu_percent: float | None = Field(default=None, allow_inf_nan=False)
    cpu_seconds: float | None = Field(default=None, allow_inf_nan=False)
    sample_count: int = 0
    measurement_source: str = "sampled_docker_stats"
    sampled: bool = True
    oom_killed: bool = False
    requested_ram_mb: int | None = None
    requested_cpus: float | None = Field(default=None, allow_inf_nan=False)
    ram_limit_source: str | None = None
    cpu_limit_source: str | None = None
    sampled_peak_ram_bytes: int | None = Field(
        default=None,
        description=(
            "Highest sampled RAM in use across all containers, without inactive page cache. "
            "peak_ram_bytes is the cgroup peak when measurement_source is cgroup_v2, "
            "which also counts page cache."
        ),
    )
    containers: list[ContainerPeakView] | None = Field(
        default=None,
        description="Sampled peaks per container, highest RAM first (single-run details only).",
    )


class RerunLinkView(BaseModel):
    """A run that reruns a failed job of another run (ACT-37)."""

    run_id: str
    job: str | None = None
    status: str


class RunPublicView(BaseModel):
    id: str
    repo: str
    ref: str
    commit_sha: str | None
    workflow: str | None
    event: str | None
    private: bool
    has_overlay: bool | None = None
    has_replacement_workflow: bool | None = None
    overlay_files: list[str] | None = None
    status: str
    exit_code: int | None
    error_message: str | None = None
    wait_reason: str | None = None
    created_at: str
    started_at: str | None
    finished_at: str | None
    queue_seconds: float | None = None
    duration_seconds: float | None
    triggered_by: str | None = None
    group: str | None = None
    replaced_by_run_id: str | None = None
    resources: RunResourceMetricsView | None = None
    job: str | None = None
    partial: bool = Field(
        default=False,
        description="True when only some jobs ran (a job was chosen), so a pass is not a full pass.",
    )
    reused: bool = Field(
        default=False,
        description="True when nothing ran: the result was copied from an identical recent pass.",
    )
    reused_from_run_id: str | None = None
    merged_into_existing: bool | None = Field(
        default=None,
        description="Set on a trigger response when an identical queued run was returned instead of a new one.",
    )
    rerun_of_run_id: str | None = Field(
        default=None,
        description="Set when this partial run reruns a failed job of that run.",
    )
    partial_reason: str | None = Field(
        default=None,
        description="Why the run is partial, e.g. 'partial — reruns failed jobs of run run_…'.",
    )
    reruns: list[RerunLinkView] | None = Field(
        default=None,
        description="Single-run reads only: the runs that rerun this run's failed jobs.",
    )
    schedule_id: int | None = Field(
        default=None,
        description="The schedule that started this run (ACT-39), or null.",
    )


class RerunFailedJobsResponse(BaseModel):
    rerun_of_run_id: str
    jobs: list[str] = Field(description="The failed job IDs, one new partial run each.")
    runs: list[RunPublicView]


class StepLogView(BaseModel):
    job_id: str
    job_name: str
    step_id: str
    step_name: str
    stage: str
    status: str
    exit_code: int | None
    started_at: str | None
    finished_at: str | None
    duration_seconds: float | None = None
    log: str


class JobLogGroupView(BaseModel):
    job_id: str
    job_name: str
    status: str
    steps: list[StepLogView]


class RunLogsResponse(BaseModel):
    run_id: str
    repo: str
    status: str
    private: bool
    jobs: list[JobLogGroupView]
    raw_log: str
    partial: bool = False


class SetResourceLimitsRequest(BaseModel):
    """Set or clear a repository's default limits, or one workflow's limits.

    A missing or null value clears that limit. Without ``workflow``, the repository's
    defaults change; with it, only that workflow's limits change.
    """

    workflow: str | None = Field(
        default=None,
        max_length=512,
        description="Workflow file, e.g. .github/workflows/ci.yml. Leave out to set the repository's defaults.",
    )
    ram_mb: int | None = Field(
        default=None,
        description="RAM limit in MiB (64 to the server's run RAM budget). Null clears it.",
    )
    cpus: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="CPU core limit (above 0, up to the server's CPU budget). Null clears it.",
    )


class WorkflowLimitView(BaseModel):
    workflow: str
    ram_mb: int | None = None
    cpus: float | None = Field(default=None, allow_inf_nan=False)
    updated_at: str


class ServerLimitsView(BaseModel):
    enforced: bool
    ram_budget_mb: int | None = None
    cpu_budget: float | None = Field(default=None, allow_inf_nan=False)
    default_run_ram_mb: int | None = None
    default_run_cpus: float | None = Field(default=None, allow_inf_nan=False)


class ResourceLimitsView(BaseModel):
    repo: str
    default_ram_mb: int | None = None
    default_cpus: float | None = Field(default=None, allow_inf_nan=False)
    workflows: list[WorkflowLimitView]
    server: ServerLimitsView
    order: list[str] = ["request", "workflow", "repo", "default"]


class SetDrainRequest(BaseModel):
    draining: bool = Field(
        ...,
        description=(
            "True stops new runs from starting while active runs finish; queued runs stay "
            "queued. False lets the queue continue."
        ),
    )


class QueueStatusView(BaseModel):
    draining: bool
    drain_started_at: str | None = None
    active_runs: int
    queued_runs: int
    safe_to_restart: bool = Field(
        description="True while draining once no run is active, so a restart fails no run."
    )


class RunArtifactFileView(BaseModel):
    """One file kept from a run's ``actions/upload-artifact`` uploads (ACT-36)."""

    id: int
    artifact: str = Field(description="The artifact's name, as the workflow gave it.")
    path: str = Field(description="The file's path inside the artifact.")
    size_bytes: int
    download_url: str = Field(
        description=(
            "Path on this server that downloads the file. API and MCP clients send their bearer "
            "token with it."
        )
    )


class RunArtifactsView(BaseModel):
    run_id: str
    keeping_enabled: bool = Field(
        description="Whether this server keeps new runs' artifacts (ACT_CI_ARTIFACTS_MAX_MB)."
    )
    files: list[RunArtifactFileView]
    total_bytes: int = 0
    truncated: bool = Field(
        default=False,
        description="True if a size limit or a full disk stopped some files being kept.",
    )
    note: str = ""
    download_allowed: bool = Field(
        default=True,
        description=(
            "Whether this token may download the files. Viewer tokens can only list them unless "
            "the server sets ACT_CI_ARTIFACTS_VIEWER_DOWNLOAD=1, because Act-CI can't hide "
            "secrets inside artifact files."
        ),
    )
    kept_at: str | None = None
    expires_at: str | None = Field(
        default=None, description="When they'll be deleted (UTC), or null if they don't expire."
    )
