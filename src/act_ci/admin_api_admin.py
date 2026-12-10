"""``/admin/api`` routes of the admin pages (ACT-49): API tokens, Activity, Backup, GitHub and
Impact. They call the same functions as the server's pages, so validation stays in one place.

The router comes from ``admin_api.new_admin_api_router``: admin access, then (for changes) the
origin and CSRF checks run before any body is read, and bearer tokens are refused.

Secrets: a new API token's value is returned once, by ``POST /tokens``, and never again. GitHub
tokens and the webhook secret are write-only: responses say only whether one is saved, and a blank
value keeps the saved one. Error messages never repeat a submitted value.

The backup download stays a form POST to ``/backup/download`` (``backup_routes``); ``GET /backup``
gives the page what it shows.
"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import Query, Request

from act_ci import backup, insights
from act_ci import github_store as store
from act_ci.admin_api import new_admin_api_router
from act_ci.admin_api_admin_models import (
    AdminActivity,
    AdminActivityCounts,
    AdminActivityEntry,
    AdminApproval,
    AdminApproved,
    AdminBackup,
    AdminCreatedToken,
    AdminGitHub,
    AdminGitHubRepo,
    AdminGitHubRepoOptions,
    AdminGitHubSettings,
    AdminGitHubTokens,
    AdminGitHubWebhook,
    AdminImpact,
    AdminImpactRepo,
    AdminImpactSettings,
    AdminPrCommit,
    AdminQueueLimitRange,
    AdminQueueLimitsUpdate,
    AdminToken,
    AdminTokenCreate,
    AdminTokens,
)
from act_ci.admin_views import BLOCKED_AUDIT_PREFIXES
from act_ci.config import Settings
from act_ci.db import Database
from act_ci.github import parse_github_repo
from act_ci.github_integration import GitHubIntegration
from act_ci.models import NotFoundError
from act_ci.queue_policy import MAX_ACTIVE_RUNS_LIMIT, PRIORITY_MAX, PRIORITY_MIN
from act_ci.service import CiService

admin_pages_router = new_admin_api_router()

# The server's pages list this many fork commits waiting, and recent PR commits.
WAITING_COMMITS_LIMIT = 100
RECENT_COMMITS_LIMIT = 50
ACTIVITY_DEFAULT_LIMIT = 200
ACTIVITY_MAX_LIMIT = 1000

# Saves that keep the fields left out read the saved values first: one at a time, so two partial
# saves never undo each other.
_partial_save = threading.Lock()

_TOKEN_COLUMNS = (
    "id, name, role, token_prefix, created_at, last_used_at, revoked_at, "
    "max_active_runs, queue_priority"
)


def _service(request: Request) -> CiService:
    return request.app.state.service


# ---- API tokens ----


def _token(row: Any) -> AdminToken:
    return AdminToken(
        id=int(row["id"]),
        name=row["name"],
        role=row["role"],
        token_prefix=row["token_prefix"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"] or None,
        revoked_at=row["revoked_at"] or None,
        max_active_runs=row["max_active_runs"],
        queue_priority=int(row["queue_priority"] or 0),
    )


def _get_token(db: Database, token_id: int) -> AdminToken:
    with db.connection(write=False) as conn:
        row = conn.execute(
            f"SELECT {_TOKEN_COLUMNS} FROM tokens WHERE id = ?", (token_id,)
        ).fetchone()
    if row is None:
        raise NotFoundError("Token not found")
    return _token(row)


@admin_pages_router.get("/tokens", response_model=AdminTokens)
def admin_tokens(request: Request) -> AdminTokens:
    """Every token, newest first, with its queue limits (one query). Never a token's value."""
    with _service(request).db.connection(write=False) as conn:
        rows = conn.execute(f"SELECT {_TOKEN_COLUMNS} FROM tokens ORDER BY id DESC").fetchall()
    return AdminTokens(
        tokens=[_token(r) for r in rows],
        limits=AdminQueueLimitRange(
            max_active_runs_max=MAX_ACTIVE_RUNS_LIMIT,
            priority_min=PRIORITY_MIN,
            priority_max=PRIORITY_MAX,
        ),
    )


@admin_pages_router.post("/tokens", response_model=AdminCreatedToken, status_code=201)
def admin_create_token(body: AdminTokenCreate, request: Request) -> AdminCreatedToken:
    """Create a token. Its value is in this response only: Act-CI keeps only its hash."""
    svc = _service(request)
    # Check the limits first, so a bad value creates nothing.
    svc.clean_queue_limits(body.max_active_runs, body.queue_priority)
    meta, raw_token = svc.create_token(name=body.name, role=body.role)
    svc.set_token_queue_limits_admin(
        int(meta["id"]), max_active_runs=body.max_active_runs, queue_priority=body.queue_priority
    )
    return AdminCreatedToken(token=_get_token(svc.db, int(meta["id"])), value=raw_token)


@admin_pages_router.post("/tokens/{token_id}/revoke", response_model=AdminToken)
def admin_revoke_token(token_id: int, request: Request) -> AdminToken:
    svc = _service(request)
    if not svc.revoke_token(token_id):
        raise NotFoundError("Token not found")
    return _get_token(svc.db, token_id)


@admin_pages_router.put("/tokens/{token_id}/queue", response_model=AdminToken)
def admin_token_queue_limits(
    token_id: int, body: AdminQueueLimitsUpdate, request: Request
) -> AdminToken:
    """Change a token's queue limits; a field left out keeps its saved value."""
    svc = _service(request)
    sent = body.model_fields_set
    with _partial_save:
        # 404 without repeating the ID, as the service's message would.
        saved = _get_token(svc.db, token_id)
        svc.set_token_queue_limits_admin(
            token_id,
            max_active_runs=body.max_active_runs if "max_active_runs" in sent else saved.max_active_runs,
            queue_priority=saved.queue_priority if body.queue_priority is None else body.queue_priority,
        )
    return _get_token(svc.db, token_id)


# ---- Activity ----


def activity_outcome(result: str) -> str:
    """allowed, blocked or other, as the server's Activity page colours a result."""
    if result == "ok" or result.startswith("noop"):
        return "allowed"
    if result.startswith(BLOCKED_AUDIT_PREFIXES):
        return "blocked"
    return "other"


@admin_pages_router.get("/activity", response_model=AdminActivity)
def admin_activity(
    request: Request,
    limit: int = Query(default=ACTIVITY_DEFAULT_LIMIT, ge=1, le=ACTIVITY_MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=2**62),
) -> AdminActivity:
    """One page of the audit log, newest first, and counts over that page."""
    db = _service(request).db
    with db.connection(write=False) as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, source, token_name, role, action, repo_name, run_id, result
            FROM audit_logs ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
        total = int(conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0])
    entries = [
        AdminActivityEntry(
            id=int(r["id"]),
            created_at=r["created_at"],
            source=r["source"],
            token_name=r["token_name"],
            role=r["role"] or None,
            action=r["action"],
            repo_name=r["repo_name"] or None,
            run_id=r["run_id"] or None,
            result=r["result"],
            outcome=activity_outcome(r["result"]),
        )
        for r in rows
    ]
    return AdminActivity(
        entries=entries,
        total=total,
        limit=limit,
        offset=offset,
        counts=AdminActivityCounts(
            allowed=sum(1 for e in entries if e.outcome == "allowed"),
            blocked=sum(1 for e in entries if e.outcome == "blocked"),
            other=sum(1 for e in entries if e.outcome == "other"),
            api=sum(1 for e in entries if e.source == "api"),
            mcp=sum(1 for e in entries if e.source == "mcp"),
        ),
    )


# ---- Backup ----


@admin_pages_router.get("/backup", response_model=AdminBackup)
def admin_backup(request: Request) -> AdminBackup:
    """What the Backup page shows. The download itself stays a form POST to /backup/download."""
    settings: Settings = request.app.state.settings
    gate: backup.BackupGate = request.app.state.backup_gate
    try:
        db_bytes = settings.db_path.stat().st_size
    except OSError:
        db_bytes = 0
    return AdminBackup(
        key_location=backup.master_key_location(settings.data_dir, settings.master_key_env),
        key_from_env=bool(settings.master_key_env and len(settings.master_key_env.strip()) >= 16),
        key_id=request.app.state.secret_box.key_fingerprint()[:16],
        data_dir=str(settings.data_dir),
        db_bytes=db_bytes,
        busy=gate.busy,
        not_included=list(backup.NOT_INCLUDED),
    )


# ---- GitHub ----


def _github(request: Request) -> GitHubIntegration:
    return request.app.state.github


def _github_settings(gh: GitHubIntegration) -> AdminGitHubSettings:
    view = gh.settings_view()
    return AdminGitHubSettings(
        has_read_token=view["has_read_token"],
        has_status_token=view["has_status_token"],
        webhook_enabled=view["webhook_enabled"],
        has_webhook_secret=view["has_webhook_secret"],
        public_base_url=view["public_base_url"] or "",
        webhook_path=view["webhook_path"],
        poll_seconds=int(view["poll_seconds"]),
    )


def _github_repo(repo: Any, options: dict[str, Any]) -> AdminGitHubRepo:
    owner_repo = parse_github_repo(repo["git_url"])
    return AdminGitHubRepo(
        id=int(repo["id"]),
        name=repo["name"],
        github_repo=f"{owner_repo[0]}/{owner_repo[1]}" if owner_repo else None,
        pr_auto_run=bool(options.get("pr_auto_run")),
        post_statuses=bool(options.get("post_statuses")),
    )


def _pr_commit(row: dict[str, Any]) -> AdminPrCommit:
    return AdminPrCommit(
        id=int(row["id"]),
        repo_name=row["repo_name"],
        pr_number=int(row["pr_number"]),
        head_sha=row["head_sha"],
        head_ref=row["head_ref"] or "",
        head_repo=row["head_repo"] or "",
        is_fork=bool(row["is_fork"]),
        state=row["state"],
        approved_by=row["approved_by"] or None,
        approved_at=row["approved_at"] or None,
        run_id=row["run_id"] or None,
        created_at=row["created_at"],
    )


def _repos(db: Database) -> list[dict[str, Any]]:
    """Every repo's id, name and URL (no credentials or secrets), by name."""
    with db.connection(write=False) as conn:
        return [
            dict(r)
            for r in conn.execute("SELECT id, name, git_url FROM repos ORDER BY name ASC")
        ]


@admin_pages_router.get("/github", response_model=AdminGitHub)
def admin_github(request: Request) -> AdminGitHub:
    """Settings (tokens and the webhook secret only as saved or not), per-repo options, fork
    commits waiting for approval and recent PR commits."""
    gh = _github(request)
    db: Database = request.app.state.db
    options = store.list_repo_settings(db)
    return AdminGitHub(
        settings=_github_settings(gh),
        repos=[_github_repo(r, options.get(int(r["id"]), {})) for r in _repos(db)],
        waiting=[
            _pr_commit(c)
            for c in store.list_pr_commits(
                db, states=("awaiting_approval",), limit=WAITING_COMMITS_LIMIT
            )
        ],
        recent=[_pr_commit(c) for c in store.list_pr_commits(db, limit=RECENT_COMMITS_LIMIT)],
    )


@admin_pages_router.put("/github/settings", response_model=AdminGitHubSettings)
def admin_github_tokens(body: AdminGitHubTokens, request: Request) -> AdminGitHubSettings:
    """Save the GitHub tokens (a blank one keeps the saved one) and the results link (left out:
    kept)."""
    gh = _github(request)
    with _partial_save:
        base_url = body.public_base_url
        if base_url is None:
            base_url = _github_settings(gh).public_base_url
        gh.save_tokens_admin(
            read_token=body.read_token,
            clear_read_token=body.clear_read_token,
            status_token=body.status_token,
            clear_status_token=body.clear_status_token,
            public_base_url=base_url,
        )
    return _github_settings(gh)


@admin_pages_router.put("/github/webhook-settings", response_model=AdminGitHubSettings)
def admin_github_webhook(body: AdminGitHubWebhook, request: Request) -> AdminGitHubSettings:
    """Turn the webhook on or off (left out: kept); a blank secret keeps the saved one."""
    gh = _github(request)
    with _partial_save:
        enabled = body.enabled
        if enabled is None:
            enabled = _github_settings(gh).webhook_enabled
        gh.save_webhook_admin(enabled=enabled, secret=body.secret)
    return _github_settings(gh)


@admin_pages_router.put("/github/repos/{repo_id}", response_model=AdminGitHubRepo)
def admin_github_repo(
    repo_id: int, body: AdminGitHubRepoOptions, request: Request
) -> AdminGitHubRepo:
    gh = _github(request)
    db: Database = request.app.state.db
    repo = db.get_repo_by_id(repo_id)
    if repo is None:
        raise NotFoundError("Repository not found")
    with _partial_save:
        old = store.get_repo_settings(db, repo_id)
        saved = gh.set_repo_options_admin(
            repo_id,
            pr_auto_run=bool(old["pr_auto_run"]) if body.pr_auto_run is None else body.pr_auto_run,
            post_statuses=bool(old["post_statuses"]) if body.post_statuses is None else body.post_statuses,
        )
    return _github_repo(repo, saved)


@admin_pages_router.post("/github/commits/{commit_id}/approve", response_model=AdminApproved)
def admin_github_approve(commit_id: int, body: AdminApproval, request: Request) -> AdminApproved:
    """Approve one fork commit and queue its run, recording who approved it."""
    run = _github(request).approve_commit_admin(commit_id, body.approved_by)
    return AdminApproved(run_id=run["id"])


# ---- Impact ----


def _impact(request: Request, days: int) -> AdminImpact:
    svc = _service(request)
    cfg: Settings = request.app.state.settings
    summary = insights.impact_summary(
        svc.db, cfg, days=days, slot_count=len(cfg.effective_docker_hosts())
    )
    return AdminImpact(
        **summary,
        window_choices=list(insights.IMPACT_WINDOW_CHOICES_DAYS),
        repos=[AdminImpactRepo(id=int(r["id"]), name=r["name"]) for r in _repos(svc.db)],
    )


@admin_pages_router.get("/impact", response_model=AdminImpact)
def admin_impact(
    request: Request,
    days: int = Query(default=insights.DEFAULT_IMPACT_WINDOW_DAYS, ge=0, le=100_000),
) -> AdminImpact:
    """Queue, capacity and estimated cost over the last ``days`` (one of ``window_choices``;
    another value gets the default, as on the server's page)."""
    return _impact(request, days)


@admin_pages_router.put("/impact/settings", response_model=AdminImpact)
def admin_impact_settings(
    body: AdminImpactSettings,
    request: Request,
    days: int = Query(default=insights.DEFAULT_IMPACT_WINDOW_DAYS, ge=0, le=100_000),
) -> AdminImpact:
    """Save the rate and the repositories to count (a field left out is kept); returns the page's
    numbers with them."""
    db = _service(request).db
    rate = None if body.rate_per_minute is None else insights.parse_rate(body.rate_per_minute)
    with _partial_save:
        old = insights.get_impact_settings(db)
        insights.save_impact_settings(
            db,
            rate_per_minute=old["rate_per_minute"] if body.rate_per_minute is None else rate,
            repo_ids=old["repo_ids"] if body.repo_ids is None else list(body.repo_ids),
        )
    return _impact(request, days)
