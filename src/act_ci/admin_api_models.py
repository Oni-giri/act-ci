"""Response models of ``/admin/api``. The React app's types are generated from them
(``scripts/admin_api_types.py``), so every route declares one.

Routes that build their JSON themselves (the log read pool's routes) still declare the model it
matches; a test checks their real responses against it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from act_ci.admin_views import ProjectColor
from act_ci.failed_tests import RunFailuresResponse
from act_ci.models import RunArtifactsView, RunPublicView


# The app switches on these, so its types list them. ``db.VALID_RUN_STATUSES`` and the statuses
# the runner gives steps (``service.job_status`` gives a job one of them); tests check both.
RunStatus = Literal["queued", "running", "passed", "failed", "cancelled", "timed_out"]
StepStatus = Literal["running", "passed", "failed", "cancelled", "skipped"]


class SafeValueError(ValueError):
    """A request validator's error whose message names no submitted value, so ``/admin/api``
    shows it as it is. Any other ``ValueError`` or ``AssertionError`` gets a fixed message."""


class AdminFieldError(BaseModel):
    """One field that failed validation. Never includes the submitted value."""

    loc: list[str]
    msg: str
    type: str


class AdminError(BaseModel):
    """Every ``/admin/api`` error."""

    detail: str
    code: str = Field(
        description=(
            "What went wrong, for the app to act on: login_required (401), access_refused, "
            "bearer_rejected, csrf_invalid, origin_rejected (403), not_found, "
            "method_not_allowed, invalid_request (422), internal_error (500), and others."
        )
    )
    fields: list[AdminFieldError] | None = Field(
        default=None, description="Only on invalid_request (422): the fields that failed."
    )


# ---- Session and sidebar ----


class AdminSession(BaseModel):
    csrf_token: str = Field(
        description="Send it as X-CSRF-Token with every request that changes data."
    )
    password_login: bool = Field(
        description="True when ACT_CI_ADMIN_PASSWORD is set, so signing out makes sense."
    )
    version: str
    build_id: str | None = Field(
        description="The web interface build the server has, or null without one."
    )


class ShellRepo(BaseModel):
    id: int
    name: str
    color: ProjectColor
    run_count: int = Field(description="Its runs among the newest 500.")


class ShellCounts(BaseModel):
    runs: int = Field(description="Runs counted: the newest 500 at most.")
    needs_you: int
    needs_you_failed: bool = Field(
        description="True when Needs you has an unresolved failure: show its count, in red."
    )
    repos: int
    active_tokens: int
    blocked_requests: int = Field(description="Among the newest 200 activity entries.")


class AdminShell(BaseModel):
    repos: list[ShellRepo]
    counts: ShellCounts


# ---- Run details, report and logs (ACT-43) ----


class AdminRunStep(BaseModel):
    job_id: str
    job_name: str
    step_id: str
    seq: int = Field(description="The order steps started in, across the run's jobs")
    step_name: str
    stage: str
    status: StepStatus
    exit_code: int | None
    started_at: str | None
    finished_at: str | None
    duration_seconds: float | None
    log_chars: int


class AdminRunJob(BaseModel):
    job_id: str
    job_name: str
    status: StepStatus
    steps: list[AdminRunStep]


class AdminRun(RunPublicView):
    """``/api/v1``'s run, with its statuses listed."""

    status: RunStatus


class AdminRunDetails(BaseModel):
    run: AdminRun
    jobs: list[AdminRunJob]
    replacement_workflow: str | None = Field(description="Masked.")
    masker_tag: str


class AdminRunReport(BaseModel):
    failures: RunFailuresResponse | None
    failures_text: str
    artifacts: RunArtifactsView


class AdminStepLog(BaseModel):
    job_id: str
    step_id: str
    found: bool
    deferred: bool = Field(description="Not read this time: ask again with the same cursor.")
    text: str
    reset: bool = Field(description="Replace the step's text with this text instead of adding it.")
    cursor: str | None
    complete: bool
    log_chars: int | None


class AdminStepLogs(BaseModel):
    run_id: str
    status: RunStatus
    steps: list[AdminStepLog]
