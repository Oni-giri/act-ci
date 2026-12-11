"""``/admin/api`` routes of the Repositories, Limits and Schedules pages (ACT-48).

They call the same ``CiService`` methods as the server's pages, so validation stays in one place,
with the admin API's checks (access, then CSRF and origin for changes, before the body is read).

Secrets and credentials:

- Responses never hold a credential or a secret value: only whether a credential is saved and the
  secrets' names.
- A blank credential keeps the saved one, but only for the same type: switching a repository from
  a token to a deploy key (or back), or the Git connection from one to the other, needs the new
  value, so a saved token is never relabelled as a key.
- Error messages never repeat a credential or a secret: secret lines are reported by their line
  number only (a value pasted on a line of its own would otherwise come back as its "name").

Changes that can start queued runs (queue limits, Run HEAD) run on the event loop, as the server's
pages do: the worker's wake-up event isn't thread-safe. Reads run in worker threads.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import Request
from starlette.concurrency import run_in_threadpool

from act_ci import insights, schedules
from act_ci.admin_api import new_admin_api_router
from act_ci.admin_api_repos_models import (
    AdminRepo,
    AdminRepoLimits,
    AdminRepos,
    AdminRepoSchedules,
    CacheCleared,
    DependencyCache,
    GitConnection,
    GitConnectionUpdate,
    LimitsUpdate,
    RamSuggestion,
    RepoCreate,
    RepoFormDefaults,
    RepoRemoved,
    RepoUpdate,
    RunnerSlot,
    RunStarted,
    ScheduleInput,
    SuggestionAccept,
)
from act_ci.admin_views import project_color
from act_ci.branch_secrets import default_branch_only_keys
from act_ci.config import DEFAULT_TIMEOUT_SECONDS, Settings
from act_ci.models import (
    ApiError,
    NotFoundError,
    SetResourceLimitsRequest,
    TriggerRunRequest,
    ValidationApiError,
)
from act_ci.queue_policy import MAX_ACTIVE_RUNS_LIMIT, PRIORITY_MAX, PRIORITY_MIN
from act_ci.reuse import MAX_REUSE_HOURS
from act_ci.schedules import ScheduleView
from act_ci.service import (
    SECRET_KEY_RE,
    CiService,
    clean_runner_build_mode,
    validate_job_allowed_networks,
    validate_relative_workspace_path,
)

router = new_admin_api_router()

MAX_TIMEOUT_SECONDS = 86400
PER_REPO_CREDENTIALS = ("token", "deploy_key")
CREDENTIAL_NAMES = {"token": "HTTPS access token", "deploy_key": "SSH deploy key"}


def _svc(request: Request) -> CiService:
    return request.app.state.service


def _admin_principal():  # noqa: ANN202 - imported late: ui_routes imports this module's peers
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    return ADMIN_PRINCIPAL


# SQLite's largest row id: a bigger one in the address can't exist (and can't be bound).
MAX_ROW_ID = 2**63 - 1


def _repo_or_404(svc: CiService, repo_id: int) -> dict[str, Any]:
    row = svc.db.get_repo_by_id(repo_id) if 0 < repo_id <= MAX_ROW_ID else None
    if not row:
        raise NotFoundError(f"Repository id={repo_id} not found")
    return row


def _schedule_id_or_404(schedule_id: int) -> int:
    if not 0 < schedule_id <= MAX_ROW_ID:
        raise NotFoundError("Schedule not found")
    return schedule_id


# ---- Shared with the server's Repositories page ----


def repo_view(row: dict[str, Any], settings: Settings, index: int) -> AdminRepo:
    """One repository as both UIs show it. ``index`` is its place in name order (its colour)."""
    secret_keys = sorted(json.loads(row.get("secret_keys_json") or "[]"))
    runner_build = str(row.get("runner_build") or "off")
    return AdminRepo(
        id=int(row["id"]),
        name=row["name"],
        color=project_color(index),
        git_url=row["git_url"],
        credential_type=row["credential_type"],
        has_credential=bool(row["encrypted_credential"]),
        default_image=row["default_image"],
        timeout_seconds=int(row["timeout_seconds"]),
        allow_dind=bool(settings.allow_dind_jobs and row.get("allow_dind")),
        reuse_max_age_hours=int(row.get("reuse_max_age_hours") or 0),
        max_active_runs=row.get("max_active_runs"),
        queue_priority=int(row.get("queue_priority") or 0),
        cancel_outdated_branches=bool(row.get("cancel_outdated_branches")),
        default_branch=row.get("default_branch") or "",
        secret_keys=secret_keys,
        default_branch_secret_keys=sorted(default_branch_only_keys(row) & set(secret_keys)),
        job_allowed_networks=str(row.get("job_allowed_networks") or "").split(),
        runner_build=runner_build if runner_build in ("off", "fail", "fallback") else "off",  # type: ignore[arg-type]
        default_ram_mb=row.get("default_ram_mb"),
        default_cpus=row.get("default_cpus"),
        updated_at=row["updated_at"],
    )


def _repo_by_id_view(svc: CiService, repo_id: int) -> AdminRepo:
    rows = svc.db.list_repos()
    for idx, row in enumerate(rows):
        if int(row["id"]) == repo_id:
            return repo_view(row, svc.settings, idx)
    raise NotFoundError(f"Repository id={repo_id} not found")


# ---- Secrets (.env text) ----


def unquote_dotenv_value(raw_val: str) -> str:
    val = raw_val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        quote = val[0]
        inner = val[1:-1]
        if quote == "'":
            return inner
        # Unescape standard double-quoted dotenv sequences
        out_chars: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt == "n":
                    out_chars.append("\n")
                elif nxt == "r":
                    out_chars.append("\r")
                elif nxt == "t":
                    out_chars.append("\t")
                elif nxt in ('"', "\\", "$"):
                    out_chars.append(nxt)
                else:
                    out_chars.append(ch)
                    out_chars.append(nxt)
                i += 2
            else:
                out_chars.append(ch)
                i += 1
        return "".join(out_chars)
    return val


def parse_secret_lines(text: str, what: str) -> dict[str, str]:
    """``KEY=VALUE`` lines, as the server's page reads them (``export``, quotes, comments), but
    errors name the line, never its text: a value pasted alone must not come back in a message."""
    out: dict[str, str] = {}
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            line = stripped[len("export ") :]
        if "=" not in line:
            raise ValidationApiError(f"{what}, line {idx}: expected KEY=VALUE")
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            raise ValidationApiError(f"{what}, line {idx}: the name before = is missing")
        if not SECRET_KEY_RE.match(key):
            raise ValidationApiError(
                f"{what}, line {idx}: a name has letters, digits and _ only, "
                "doesn't start with a digit, and has 128 characters at most"
            )
        out[key] = unquote_dotenv_value(val)
    return out


def _clean_marks(keys: list[str] | None) -> set[str]:
    clean: set[str] = set()
    for raw in keys or []:
        key = raw.strip()
        if key and not SECRET_KEY_RE.match(key):
            raise ValidationApiError("Default branch only: not a secret name")
        if key:
            clean.add(key)
    return clean


def _networks_text(networks: list[str] | None) -> str:
    return "\n".join(n.strip() for n in networks or [] if n.strip())


def _check_credential(
    credential_type: str, value: str, saved_type: str | None, has_saved: bool
) -> None:
    if credential_type not in PER_REPO_CREDENTIALS:
        if value:
            # The service would drop it, and the caller would think it was saved.
            raise ValidationApiError(
                "Only a per-repo token or deploy key saves a credential (credential_type "
                "token or deploy_key): choose one, or leave the credential blank"
            )
        return
    if value:
        return
    if has_saved and saved_type == credential_type:
        return
    raise ValidationApiError(
        f"Paste the {CREDENTIAL_NAMES[credential_type]}: this repository has none saved"
    )


# ---- Repositories ----


@router.get("/repos", response_model=AdminRepos)
def admin_repos(request: Request) -> AdminRepos:
    """Repositories (no credential or secret values), the Git connection, runner slots, form
    defaults and the dependency cache (sync: a worker thread)."""
    svc = _svc(request)
    cfg: Settings = request.app.state.settings
    worker = request.app.state.worker
    dep_cache = worker.dep_cache
    status = svc.get_global_git_credential_status()
    return AdminRepos(
        repos=[repo_view(r, cfg, idx) for idx, r in enumerate(svc.db.list_repos())],
        git_connection=GitConnection(
            configured=bool(status["configured"]),
            type=status["type"],
            updated_at=status.get("updated_at"),
        ),
        slots=[RunnerSlot(**s) for s in worker.slot_statuses()],
        defaults=RepoFormDefaults(
            default_image=cfg.default_runner_image,
            timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
            max_timeout_seconds=MAX_TIMEOUT_SECONDS,
            max_reuse_hours=MAX_REUSE_HOURS,
            max_active_runs_limit=MAX_ACTIVE_RUNS_LIMIT,
            priority_min=PRIORITY_MIN,
            priority_max=PRIORITY_MAX,
            allow_dind_jobs=bool(cfg.allow_dind_jobs),
            server_job_networks=list(cfg.job_allowed_networks),
        ),
        dependency_cache=(
            DependencyCache(
                saved_bytes=dep_cache.saved_bytes(),
                max_bytes=dep_cache.max_bytes,
                problem=worker.cache_problem(),
            )
            if dep_cache.enabled
            else None
        ),
    )


@router.post("/repos", response_model=AdminRepo)
async def admin_create_repo(body: RepoCreate, request: Request) -> AdminRepo:
    svc = _svc(request)
    value = body.credential_value.strip()
    _check_credential(body.credential_type, value, None, False)
    networks = (
        validate_job_allowed_networks(_networks_text(body.job_allowed_networks))
        if body.job_allowed_networks
        else []
    )
    runner_build = clean_runner_build_mode(body.runner_build)
    secrets = parse_secret_lines(body.secrets_text, "Workflow secrets")
    branch_secrets = parse_secret_lines(body.default_branch_secrets_text, "Default branch only secrets")
    secrets.update(branch_secrets)
    svc.clean_queue_limits(body.max_active_runs, body.queue_priority)
    svc.clean_branch_rules(body.default_branch or "")
    created = svc.create_repo_admin(
        name=body.name,
        git_url=body.git_url,
        credential_type=body.credential_type,
        credential_value=value,
        default_image=body.default_image or "",
        timeout_seconds=(
            DEFAULT_TIMEOUT_SECONDS if body.timeout_seconds is None else body.timeout_seconds
        ),
        allow_dind=body.allow_dind,
        secrets_dict=secrets,
        reuse_max_age_hours=body.reuse_max_age_hours or 0,
        # Saved with the secrets, so no run sees them unmarked (ACT-32).
        default_branch_secret_keys=branch_secrets,
    )
    repo_id = int(created["id"])
    svc.set_repo_queue_limits_admin(
        repo_id, max_active_runs=body.max_active_runs, queue_priority=body.queue_priority
    )
    svc.set_repo_branch_rules_admin(
        repo_id,
        cancel_outdated_branches=body.cancel_outdated_branches,
        default_branch=body.default_branch or "",
    )
    if networks:
        svc.set_job_allowed_networks_admin(repo_id, _networks_text(networks))
    if runner_build != "off":
        svc.set_runner_build_admin(repo_id, runner_build)
    return _repo_by_id_view(svc, repo_id)


@router.put("/repos/{repo_id}", response_model=AdminRepo)
async def admin_update_repo(repo_id: int, body: RepoUpdate, request: Request) -> AdminRepo:
    """A missing field keeps the saved value; null clears it (see ``RepoUpdate``)."""
    svc = _svc(request)
    existing = _repo_or_404(svc, repo_id)
    given = body.model_fields_set

    def pick(field: str) -> Any:
        return getattr(body, field) if field in given else existing[field]

    credential_type = pick("credential_type")
    value = (body.credential_value or "").strip()
    _check_credential(
        credential_type, value, existing["credential_type"], bool(existing["encrypted_credential"])
    )
    networks_text = (
        _networks_text(body.job_allowed_networks) if "job_allowed_networks" in given else None
    )
    if networks_text is not None:
        validate_job_allowed_networks(networks_text)
    runner_build = (
        clean_runner_build_mode(body.runner_build) if "runner_build" in given else None
    )
    secrets = parse_secret_lines(body.secrets_text or "", "Workflow secrets")
    branch_secrets = parse_secret_lines(
        body.default_branch_secrets_text or "", "Default branch only secrets"
    )
    secrets.update(branch_secrets)
    max_active = body.max_active_runs if "max_active_runs" in given else existing["max_active_runs"]
    priority = (
        (body.queue_priority or 0)
        if "queue_priority" in given
        else int(existing.get("queue_priority") or 0)
    )
    svc.clean_queue_limits(max_active, priority)
    default_branch = (
        (body.default_branch or "")
        if "default_branch" in given
        else (existing.get("default_branch") or "")
    )
    svc.clean_branch_rules(default_branch)
    marks = (
        _clean_marks(body.default_branch_secret_keys)
        if "default_branch_secret_keys" in given
        else set(default_branch_only_keys(existing))
    )
    marks |= set(branch_secrets)

    svc.update_repo_admin(
        repo_id,
        name=pick("name"),
        git_url=pick("git_url"),
        credential_type=credential_type,
        credential_value=value,
        keep_existing_credential=True,
        default_image=(body.default_image or "") if "default_image" in given else existing["default_image"],
        timeout_seconds=pick("timeout_seconds"),
        allow_dind=body.allow_dind if "allow_dind" in given else None,
        secrets_updates=secrets,
        replace_secrets=body.replace_secrets,
        reuse_max_age_hours=(body.reuse_max_age_hours or 0) if "reuse_max_age_hours" in given else None,
        # Saved with the secrets, so no run sees a new one unmarked (ACT-32).
        default_branch_secret_keys=marks,
    )
    if "max_active_runs" in given or "queue_priority" in given:
        svc.set_repo_queue_limits_admin(repo_id, max_active_runs=max_active, queue_priority=priority)
    if "cancel_outdated_branches" in given or "default_branch" in given:
        svc.set_repo_branch_rules_admin(
            repo_id,
            cancel_outdated_branches=bool(pick("cancel_outdated_branches")),
            default_branch=default_branch,
        )
    if networks_text is not None:
        svc.set_job_allowed_networks_admin(repo_id, networks_text)
    if runner_build is not None:
        svc.set_runner_build_admin(repo_id, runner_build)
    return _repo_by_id_view(svc, repo_id)


@router.delete("/repos/{repo_id}", response_model=RepoRemoved)
async def admin_delete_repo(repo_id: int, request: Request) -> RepoRemoved:
    """Removes the repository with its runs, schedules and artifacts."""
    svc = _svc(request)
    row = _repo_or_404(svc, repo_id)
    # On the loop like the server's page: it wakes run waiters. Artifact files are few per run.
    if not svc.delete_repo_admin(repo_id):
        raise NotFoundError(f"Repository id={repo_id} not found")
    return RepoRemoved(id=repo_id, name=row["name"])


@router.post("/repos/{repo_id}/run", response_model=RunStarted)
async def admin_run_repo_head(repo_id: int, request: Request) -> RunStarted:
    """Run HEAD: what the Repositories page's button starts (every workflow, default event)."""
    svc = _svc(request)
    row = _repo_or_404(svc, repo_id)
    run = svc.trigger_run(_admin_principal(), TriggerRunRequest(repo=row["name"], ref="HEAD"))
    return RunStarted(run_id=run.id)


@router.put("/git-credential", response_model=GitConnection)
async def admin_set_git_connection(body: GitConnectionUpdate, request: Request) -> GitConnection:
    """Connect, replace (a new value), keep (blank, same type) or disconnect (``none``)."""
    svc = _svc(request)
    value = body.value.strip()
    if body.type != "none" and not value:
        saved = svc.get_global_git_credential_status()
        if saved["configured"] and saved["type"] != body.type:
            raise ValidationApiError(
                f"Paste the {CREDENTIAL_NAMES[body.type]}: the saved connection is a "
                f"{CREDENTIAL_NAMES.get(saved['type'], 'different type')}"
            )
    status = await run_in_threadpool(
        svc.set_global_git_credential_admin, credential_type=body.type, credential_value=value
    )
    return GitConnection(
        configured=bool(status["configured"]), type=status["type"], updated_at=status.get("updated_at")
    )


@router.post("/dependency-cache/clear", response_model=CacheCleared)
async def admin_clear_dependency_cache(request: Request) -> CacheCleared:
    dep_cache = request.app.state.worker.dep_cache
    if not dep_cache.enabled:
        raise ApiError(409, "The dependency cache is off")
    try:
        size = await run_in_threadpool(dep_cache.clear)
    except (OSError, sqlite3.Error) as exc:
        raise ApiError(500, "The dependency cache could not be cleared") from exc
    return CacheCleared(cleared_bytes=int(size))


# ---- Limits ----


def _limits(svc: CiService, repo_row: dict[str, Any]) -> AdminRepoLimits:
    return AdminRepoLimits(
        repo_id=int(repo_row["id"]),
        limits=svc.resource_limits_view(repo_row),
        suggestions=[
            RamSuggestion(**s) for s in insights.ram_suggestions(svc.db, svc.settings, repo_row)
        ],
        suggestion_min_runs=insights.SUGGESTION_MIN_RUNS,
        suggestion_headroom_pct=round(insights.SUGGESTION_HEADROOM * 100),
    )


@router.get("/repos/{repo_id}/limits", response_model=AdminRepoLimits)
def admin_repo_limits(repo_id: int, request: Request) -> AdminRepoLimits:
    """Repository and workflow limits, the server's budget, and RAM suggestions."""
    svc = _svc(request)
    return _limits(svc, _repo_or_404(svc, repo_id))


@router.put("/repos/{repo_id}/limits", response_model=AdminRepoLimits)
def admin_set_repo_limits(repo_id: int, body: LimitsUpdate, request: Request) -> AdminRepoLimits:
    svc = _svc(request)
    row = _repo_or_404(svc, repo_id)
    svc.set_resource_limits(
        _admin_principal(),
        row["name"],
        SetResourceLimitsRequest(
            workflow=(body.workflow or "").strip() or None, ram_mb=body.ram_mb, cpus=body.cpus
        ),
    )
    return _limits(svc, _repo_or_404(svc, repo_id))


@router.post("/repos/{repo_id}/limits/accept", response_model=AdminRepoLimits)
def admin_accept_ram_suggestion(
    repo_id: int, body: SuggestionAccept, request: Request
) -> AdminRepoLimits:
    """Save a suggested RAM limit for a workflow (or the repository), keeping its CPU limit."""
    svc = _svc(request)
    row = _repo_or_404(svc, repo_id)
    workflow = (body.workflow or "").strip() or None
    current = svc.resource_limits_view(row)
    if workflow:
        norm = validate_relative_workspace_path(workflow)
        keep_cpus = next((w.cpus for w in current.workflows if w.workflow == norm), None)
    else:
        keep_cpus = current.default_cpus
    svc.set_resource_limits(
        _admin_principal(),
        row["name"],
        SetResourceLimitsRequest(workflow=workflow, ram_mb=body.ram_mb, cpus=keep_cpus),
    )
    return _limits(svc, _repo_or_404(svc, repo_id))


# ---- Schedules ----


def _schedule_args(body: ScheduleInput) -> dict[str, Any]:
    return {
        "cron": body.cron,
        "ref": body.ref,
        "workflow": (body.workflow or "").strip() or None,
        "event": (body.event or "").strip() or None,
        "enabled": body.enabled,
    }


@router.get("/repos/{repo_id}/schedules", response_model=AdminRepoSchedules)
def admin_repo_schedules(repo_id: int, request: Request) -> AdminRepoSchedules:
    svc = _svc(request)
    row = _repo_or_404(svc, repo_id)
    return AdminRepoSchedules(
        repo_id=repo_id,
        repo_name=row["name"],
        default_ref=row.get("default_branch") or "main",
        schedules=[schedules.to_view(r) for r in schedules.list_schedule_rows(svc, repo_id)],
        min_interval_minutes=schedules.MIN_INTERVAL_MINUTES,
        max_schedules=schedules.MAX_SCHEDULES_PER_REPO,
        draining=bool(svc.queue_control.draining),
    )


@router.post("/repos/{repo_id}/schedules", response_model=ScheduleView)
def admin_create_schedule(repo_id: int, body: ScheduleInput, request: Request) -> ScheduleView:
    svc = _svc(request)
    _repo_or_404(svc, repo_id)
    return schedules.to_view(schedules.create_schedule_admin(svc, repo_id, **_schedule_args(body)))


@router.put("/repos/{repo_id}/schedules/{schedule_id}", response_model=ScheduleView)
def admin_update_schedule(
    repo_id: int, schedule_id: int, body: ScheduleInput, request: Request
) -> ScheduleView:
    svc = _svc(request)
    _repo_or_404(svc, repo_id)
    _schedule_id_or_404(schedule_id)
    return schedules.to_view(
        schedules.update_schedule_admin(svc, repo_id, schedule_id, **_schedule_args(body))
    )


@router.delete("/repos/{repo_id}/schedules/{schedule_id}", response_model=ScheduleView)
def admin_delete_schedule(repo_id: int, schedule_id: int, request: Request) -> ScheduleView:
    """Returns the removed schedule."""
    svc = _svc(request)
    _repo_or_404(svc, repo_id)
    existing = schedules.get_schedule(svc, _schedule_id_or_404(schedule_id))
    if not existing or int(existing["repo_id"]) != repo_id:
        raise NotFoundError("Schedule not found")
    if not schedules.delete_schedule_admin(svc, repo_id, schedule_id):
        raise NotFoundError("Schedule not found")
    return schedules.to_view(existing)
