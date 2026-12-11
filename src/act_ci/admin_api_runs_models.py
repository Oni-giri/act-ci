"""Models of the Runs and Run details routes of ``/admin/api`` (ACT-47): what the React app's
types are generated from, and the request bodies, which never put a submitted value in an error.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from act_ci.admin_api_models import AdminRun, SafeValueError
from act_ci.models import QueueStatusView

# The filter a Runs tab selects: a run status, or "attention" for Needs you.
RunsFilter = Literal["", "attention", "queued", "running", "passed", "failed", "cancelled", "timed_out"]

JOB_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_\-]*")


class RunStepSummary(BaseModel):
    passed: int
    failed: int
    total: int


class RunTabCounts(BaseModel):
    queued: int
    running: int
    passed: int
    failed: int
    cancelled: int
    timed_out: int


class AdminRunsList(BaseModel):
    runs: list[AdminRun] = Field(
        description="One page of the runs that match the filters, newest first: `limit` at most, "
        "the newest before the run `before`, or the oldest after the run `after`."
    )
    repos: list[str] = Field(description="Every repository's name, for the filter and Run workflow.")
    selected_repo: str = Field(description="The repo filter as applied, or an empty string.")
    selected_status: RunsFilter = Field(
        description="The status filter as applied: an unknown one is dropped."
    )
    tab_counts: RunTabCounts = Field(description="Every run of the selected repo, by status.")
    tab_total: int = Field(description="Every run of the selected repo.")
    attention_count: int = Field(
        description="Runs that need you, among the newest 500 of the selected repo."
    )
    attention_has_failed: bool = Field(
        description="True when one of them failed or timed out: show the count, in red."
    )
    total: int = Field(description="How many runs match the filters: the selected tab's count.")
    offset: int = Field(description="How many of them are newer than this page's first run.")
    limit: int = Field(description="The most runs a page has.")
    step_summaries: dict[str, RunStepSummary] = Field(description="By run ID: step results.")
    queue: QueueStatusView


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


class AdminTriggerRun(BaseModel):
    """Run a workflow, as the Run workflow dialog and Re-run commit do. Blank text means unset."""

    repo: str = Field(min_length=1, max_length=128)
    ref: str = Field(default="HEAD", max_length=256)
    workflow: str | None = Field(default=None, max_length=512)
    event: str | None = Field(default=None, max_length=64)
    job: str | None = Field(default=None, max_length=100)
    private: bool = False
    group: str | None = Field(default=None, max_length=128)
    ram_mb: int | None = Field(default=None, ge=64, le=1048576)
    cpus: float | None = Field(default=None, gt=0, le=256, allow_inf_nan=False)

    @field_validator("repo", mode="after")
    @classmethod
    def _repo(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise SafeValueError("Choose a repository")
        return value

    @field_validator("ref", mode="after")
    @classmethod
    def _ref(cls, value: str) -> str:
        return value.strip() or "HEAD"

    @field_validator("workflow", "event", "group", mode="after")
    @classmethod
    def _blank_is_unset(cls, value: str | None) -> str | None:
        return _clean(value)

    @field_validator("job", mode="after")
    @classmethod
    def _job(cls, value: str | None) -> str | None:
        value = _clean(value)
        if value is not None and not JOB_ID_RE.fullmatch(value):
            raise SafeValueError(
                "A job ID starts with a letter or _, then letters, digits, _ or -"
            )
        return value


class AdminRunCreated(BaseModel):
    run: AdminRun
    merged_into_existing: bool = Field(
        description="True when an identical queued run was returned instead of a new one."
    )


class AdminRunActions(BaseModel):
    """What Run details may offer for a run. Fetched once, and again when the run finishes."""

    can_rerun_commit: bool = Field(
        description="False for fork pull request runs: each needs an admin to approve its commit."
    )
    rerun_jobs: list[str] = Field(
        description="The failed jobs Rerun failed jobs would rerun: empty while active, for fork "
        "pull request runs, and when no job failed."
    )


class AdminRerunFailed(BaseModel):
    rerun_of_run_id: str
    jobs: list[str]
    runs: list[AdminRun]


class AdminDrainRequest(BaseModel):
    draining: bool


class LogSize(BaseModel):
    runs: int
    bytes: int


class LogRetentionChoice(LogSize):
    days: int


class AdminLogRetention(BaseModel):
    total: LogSize
    choices: list[LogRetentionChoice]
    default_days: int


class AdminClearLogsRequest(BaseModel):
    days: int = Field(ge=1, le=3650)


class AdminLogsCleared(LogSize):
    days: int
    message: str
