"""Request and response models of ``/admin/api``'s repository routes (ACT-48): repositories,
the Git connection, the dependency cache, limits and schedules.

Credentials and secret values are only ever *sent*: no response model has a field for them.
Responses say whether one is saved (``has_credential``, ``git_connection.configured``) and list
secret names, never values.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from act_ci.admin_views import ProjectColor
from act_ci.models import ResourceLimitsView
from act_ci.schedules import ScheduleView

CredentialType = Literal["global", "none", "token", "deploy_key"]
GitConnectionType = Literal["none", "token", "deploy_key"]
RunnerBuildMode = Literal["off", "fail", "fallback"]
SlotState = Literal["ready", "busy", "cleaning", "unavailable", "off"]

# Generous caps, far above any real value, so a huge body fails fast with a clear field.
MAX_NAME_CHARS = 128
MAX_URL_CHARS = 2048
MAX_CREDENTIAL_CHARS = 64 * 1024
MAX_SECRETS_TEXT_CHARS = 256 * 1024
MAX_IMAGE_CHARS = 512
MAX_BRANCH_CHARS = 255
MAX_NETWORKS = 256
MAX_NETWORK_CHARS = 64
MAX_SECRET_KEYS = 1000
MAX_SECRET_KEY_CHARS = 128


class _Strict(BaseModel):
    """Unknown fields are refused, so a typo never silently keeps a saved value."""

    model_config = ConfigDict(extra="forbid")


# ---- Repositories ----


class AdminRepo(BaseModel):
    id: int
    name: str
    color: ProjectColor = Field(description="Its colour in the sidebar.")
    git_url: str
    credential_type: CredentialType
    has_credential: bool = Field(
        description="A per-repo token or deploy key is saved. Its value is never sent."
    )
    default_image: str
    timeout_seconds: int
    allow_dind: bool = Field(description="Docker inside jobs: only true when the server allows it.")
    reuse_max_age_hours: int
    max_active_runs: int | None
    queue_priority: int
    cancel_outdated_branches: bool
    default_branch: str
    secret_keys: list[str] = Field(description="Names of the saved secrets. Never their values.")
    default_branch_secret_keys: list[str] = Field(
        description="The saved secrets only runs of the default branch's latest commit get."
    )
    job_allowed_networks: list[str]
    runner_build: RunnerBuildMode
    default_ram_mb: int | None = Field(description="Set on the Limits page; kept by edits.")
    default_cpus: float | None = Field(default=None, allow_inf_nan=False)
    updated_at: str


class GitConnection(BaseModel):
    configured: bool
    type: GitConnectionType
    updated_at: str | None


class RunnerSlot(BaseModel):
    slot_id: str
    state: SlotState
    detail: str
    run_id: str | None


class RepoFormDefaults(BaseModel):
    default_image: str
    timeout_seconds: int
    max_timeout_seconds: int
    max_reuse_hours: int
    max_active_runs_limit: int
    priority_min: int
    priority_max: int
    allow_dind_jobs: bool = Field(description="The server allows Docker inside jobs: show the switch.")
    server_job_networks: list[str] = Field(
        description="Private networks every repository's jobs may reach (ACT_CI_JOB_ALLOWED_NETWORKS)."
    )


class DependencyCache(BaseModel):
    saved_bytes: int
    max_bytes: int
    problem: str | None = Field(description="Why jobs can't reach the cache, or null.")


class AdminRepos(BaseModel):
    repos: list[AdminRepo]
    git_connection: GitConnection
    slots: list[RunnerSlot]
    defaults: RepoFormDefaults
    dependency_cache: DependencyCache | None = Field(
        description="Null when the dependency cache is off."
    )


class RepoCreate(_Strict):
    name: str = Field(max_length=MAX_NAME_CHARS)
    git_url: str = Field(max_length=MAX_URL_CHARS)
    credential_type: CredentialType = "global"
    credential_value: str = Field(
        default="",
        max_length=MAX_CREDENTIAL_CHARS,
        description="The per-repo token or private key, for token and deploy_key.",
    )
    default_image: str | None = Field(
        default=None, max_length=MAX_IMAGE_CHARS, description="Blank or null: the server's default."
    )
    timeout_seconds: int | None = Field(default=None, description="Null: the server's default.")
    allow_dind: bool = False
    secrets_text: str = Field(
        default="", max_length=MAX_SECRETS_TEXT_CHARS, description="KEY=VALUE lines (.env)."
    )
    default_branch_secrets_text: str = Field(default="", max_length=MAX_SECRETS_TEXT_CHARS)
    reuse_max_age_hours: int | None = None
    max_active_runs: int | None = None
    queue_priority: int | None = None
    cancel_outdated_branches: bool = False
    default_branch: str | None = Field(default=None, max_length=MAX_BRANCH_CHARS)
    job_allowed_networks: list[str] | None = Field(
        default=None, max_length=MAX_NETWORKS, description="IP addresses or networks."
    )
    runner_build: RunnerBuildMode = "off"


class RepoUpdate(_Strict):
    """Change a repository. **A missing field keeps the saved value**; ``null`` clears the fields
    that can be cleared (``default_image``, ``reuse_max_age_hours``, ``max_active_runs``,
    ``queue_priority``, ``default_branch``, ``job_allowed_networks``,
    ``default_branch_secret_keys``). A blank or missing ``credential_value`` keeps the saved
    credential. ``secrets_text`` merges into the saved secrets unless ``replace_secrets`` is true.
    Resource limits are set on the Limits page and never change here."""

    # Fields that can't be cleared: missing keeps them, null is refused (no None in their types;
    # the None default only marks them as missing).
    name: str = Field(default=None, max_length=MAX_NAME_CHARS)  # type: ignore[assignment]
    git_url: str = Field(default=None, max_length=MAX_URL_CHARS)  # type: ignore[assignment]
    credential_type: CredentialType = None  # type: ignore[assignment]
    timeout_seconds: int = None  # type: ignore[assignment]
    allow_dind: bool = None  # type: ignore[assignment]
    cancel_outdated_branches: bool = None  # type: ignore[assignment]
    runner_build: RunnerBuildMode = None  # type: ignore[assignment]
    replace_secrets: bool = False
    # Blank, null or missing: keep the saved credential.
    credential_value: str | None = Field(default=None, max_length=MAX_CREDENTIAL_CHARS)
    secrets_text: str | None = Field(default=None, max_length=MAX_SECRETS_TEXT_CHARS)
    default_branch_secrets_text: str | None = Field(default=None, max_length=MAX_SECRETS_TEXT_CHARS)
    # Null clears these.
    default_image: str | None = Field(default=None, max_length=MAX_IMAGE_CHARS)
    reuse_max_age_hours: int | None = None
    max_active_runs: int | None = None
    queue_priority: int | None = None
    default_branch: str | None = Field(default=None, max_length=MAX_BRANCH_CHARS)
    job_allowed_networks: list[str] | None = Field(default=None, max_length=MAX_NETWORKS)
    default_branch_secret_keys: list[str] | None = Field(
        default=None,
        max_length=MAX_SECRET_KEYS,
        description="Saved secrets that are default branch only (the ticked names). Null: none.",
    )


class RepoRemoved(BaseModel):
    id: int
    name: str


class RunStarted(BaseModel):
    run_id: str


class GitConnectionUpdate(_Strict):
    type: GitConnectionType
    value: str = Field(
        default="",
        max_length=MAX_CREDENTIAL_CHARS,
        description="Blank keeps the saved credential (same type only). Ignored for none.",
    )


class CacheCleared(BaseModel):
    cleared_bytes: int


# ---- Limits ----


class RamSuggestion(BaseModel):
    workflow: str | None = Field(description="Null: runs that named no workflow (the repository default).")
    event: str
    target: Literal["workflow", "repo"]
    runs: int
    runs_needed: int
    peak_mb: int | None
    suggested_ram_mb: int | None
    ready: bool
    over_budget: bool
    current_ram_mb: int | None
    current_source: Literal["workflow", "repo", "default"] | None
    same_as_current: bool
    oom_runs: int
    oom_max_limit_mb: int | None
    oom_warning: bool


class AdminRepoLimits(BaseModel):
    repo_id: int
    limits: ResourceLimitsView
    suggestions: list[RamSuggestion]
    suggestion_min_runs: int
    suggestion_headroom_pct: int


class LimitsUpdate(_Strict):
    """Both values are replaced: null clears a limit. Without ``workflow``, the repository's
    defaults; with it, that workflow's (clearing both removes it)."""

    workflow: str | None = Field(default=None, max_length=512)
    ram_mb: int | None = None
    cpus: float | None = Field(default=None, allow_inf_nan=False)


class SuggestionAccept(_Strict):
    workflow: str | None = Field(default=None, max_length=512)
    ram_mb: int


# ---- Schedules ----


class AdminRepoSchedules(BaseModel):
    repo_id: int
    repo_name: str
    default_ref: str
    schedules: list[ScheduleView]
    min_interval_minutes: int
    max_schedules: int
    draining: bool = Field(description="Drain mode holds scheduled runs until it's off.")


class ScheduleInput(_Strict):
    cron: str = Field(max_length=256)
    ref: str = Field(max_length=256)
    workflow: str | None = Field(default=None, max_length=512)
    event: str | None = Field(default=None, max_length=128)
    enabled: bool = True
