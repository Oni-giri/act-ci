"""Request and response models of the admin pages' ``/admin/api`` routes (ACT-49): API tokens,
Activity, Backup, GitHub and Impact. The React app's types are generated from them.

Secrets never appear in a response model: a new API token's value is in ``AdminCreatedToken``
only (the one response that creates it), and GitHub tokens and the webhook secret are shown only
as saved or not (``has_*``).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from act_ci.github_integration import MAX_WEBHOOK_SECRET_LEN

TokenRole = Literal["operator", "viewer"]
# How the Activity page shows a result: allowed (ok, noop...), blocked (denied, unauthorized...)
# or other (errors, invalid requests...).
ActivityOutcome = Literal["allowed", "blocked", "other"]
PrCommitState = Literal["awaiting_approval", "approved", "started", "superseded", "closed", "skipped"]


class _Body(BaseModel):
    """A request body: unknown fields are refused, so a typo never silently does nothing."""

    model_config = ConfigDict(extra="forbid")


# ---- API tokens ----


class AdminToken(BaseModel):
    id: int
    name: str
    role: TokenRole
    token_prefix: str = Field(description="The first characters of the token, to recognise it.")
    created_at: str
    last_used_at: str | None
    revoked_at: str | None
    max_active_runs: int | None = Field(description="null: no limit.")
    queue_priority: int


class AdminQueueLimitRange(BaseModel):
    max_active_runs_max: int
    priority_min: int
    priority_max: int


class AdminTokens(BaseModel):
    tokens: list[AdminToken] = Field(description="Newest first. Never includes token values.")
    limits: AdminQueueLimitRange


# A number field as typed, when it isn't a whole number: the server's message says what's wrong.
_Typed = Annotated[str, Field(max_length=32)]


class AdminQueueLimits(_Body):
    max_active_runs: StrictInt | _Typed | None = Field(
        default=None, description="null or blank: no limit."
    )
    queue_priority: StrictInt | _Typed = 0


class AdminQueueLimitsUpdate(AdminQueueLimits):
    """A change to a token's queue limits. A field left out keeps its saved value, so a page
    sends only what was changed and never overwrites a newer value it didn't show."""

    queue_priority: StrictInt | _Typed | None = Field(
        default=None, description="Left out or null: keep the saved one."
    )


class AdminTokenCreate(AdminQueueLimits):
    name: str = Field(max_length=512)
    role: TokenRole


class AdminCreatedToken(BaseModel):
    token: AdminToken
    value: str = Field(
        description="The token itself, in this response only: Act-CI keeps only its hash."
    )


# ---- Activity ----


class AdminActivityEntry(BaseModel):
    id: int
    created_at: str
    source: str
    token_name: str
    role: str | None
    action: str
    repo_name: str | None
    run_id: str | None
    result: str
    outcome: ActivityOutcome


class AdminActivityCounts(BaseModel):
    """Counted over the entries shown (this page), as the server's page does."""

    allowed: int
    blocked: int
    other: int
    api: int
    mcp: int


class AdminActivity(BaseModel):
    entries: list[AdminActivityEntry] = Field(description="Newest first.")
    total: int = Field(description="Every entry recorded.")
    limit: int
    offset: int
    counts: AdminActivityCounts


# ---- Backup ----


class AdminBackup(BaseModel):
    key_location: str = Field(description="Where the master key is: a file path, or the setting.")
    key_from_env: bool
    key_id: str = Field(description="The key's one-way ID, which each backup records.")
    data_dir: str
    db_bytes: int
    busy: bool = Field(description="A backup is being made now.")
    not_included: list[str]


# ---- GitHub ----


class AdminGitHubSettings(BaseModel):
    has_read_token: bool
    has_status_token: bool
    webhook_enabled: bool
    has_webhook_secret: bool
    public_base_url: str
    webhook_path: str
    poll_seconds: int


class AdminGitHubRepo(BaseModel):
    id: int
    name: str
    github_repo: str | None = Field(description="owner/name, or null when not on github.com.")
    pr_auto_run: bool
    post_statuses: bool


class AdminPrCommit(BaseModel):
    id: int
    repo_name: str
    pr_number: int
    head_sha: str
    head_ref: str
    head_repo: str = Field(description="owner/name of the PR's branch; blank when the fork was deleted.")
    is_fork: bool
    state: PrCommitState
    approved_by: str | None
    approved_at: str | None
    run_id: str | None
    created_at: str


class AdminGitHub(BaseModel):
    settings: AdminGitHubSettings
    repos: list[AdminGitHubRepo]
    waiting: list[AdminPrCommit] = Field(description="Fork commits waiting for approval.")
    recent: list[AdminPrCommit]


class AdminGitHubTokens(_Body):
    read_token: str = Field(default="", max_length=4096, description="Blank keeps the saved one.")
    clear_read_token: StrictBool = False
    status_token: str = Field(default="", max_length=4096, description="Blank keeps the saved one.")
    clear_status_token: StrictBool = False
    public_base_url: str | None = Field(
        default=None, max_length=4096, description="Left out or null: keep the saved one. Blank: no link."
    )


class AdminGitHubWebhook(_Body):
    enabled: StrictBool | None = Field(default=None, description="Left out or null: keep as it is.")
    secret: str = Field(
        default="", max_length=MAX_WEBHOOK_SECRET_LEN * 4, description="Blank keeps the saved one."
    )


class AdminGitHubRepoOptions(_Body):
    """Left out or null: keep as it is."""

    pr_auto_run: StrictBool | None = None
    post_statuses: StrictBool | None = None


class AdminApproval(_Body):
    approved_by: str = Field(max_length=1024, description="Who approved: 1 to 64 characters.")


class AdminApproved(BaseModel):
    run_id: str


# ---- Impact ----


class AdminImpactWaits(BaseModel):
    runs: int
    average_seconds: float
    median_seconds: float
    p95_seconds: float
    max_seconds: float
    waited_over_minute: int


class AdminImpactRepoCost(BaseModel):
    repo: str
    runs: int
    jobs: int
    minutes: int
    cost: float | None


class AdminImpactCost(BaseModel):
    configured: bool
    rate_per_minute: float | None
    repo_ids: list[int]
    runs: int
    jobs: int
    minutes: int
    cost: float | None = Field(description="null when no rate is set.")
    repos: list[AdminImpactRepoCost]


class AdminImpactRepo(BaseModel):
    id: int
    name: str


class AdminImpact(BaseModel):
    days: int
    since: str
    slot_count: int
    waits: AdminImpactWaits
    full_capacity_seconds: float
    full_capacity_share: float
    waiting_seconds: float
    replaced_runs: int
    reused_runs: int
    cost: AdminImpactCost
    window_choices: list[int]
    repos: list[AdminImpactRepo] = Field(description="Every repository, for the settings.")


class AdminImpactSettings(_Body):
    """Left out or null: keep as it is."""

    rate_per_minute: str | None = Field(
        default=None, max_length=64, description="Dollars per minute as typed; blank turns it off."
    )
    repo_ids: list[StrictInt] | None = Field(default=None, max_length=10_000)
