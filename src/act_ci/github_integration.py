"""Optional GitHub integration: automatic PR runs, fork approvals, webhooks and commit statuses.

All of it is off by default. Background loops only start with the worker, never touch the
runner's scheduling, and catch every GitHub error, so GitHub problems never affect runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import posixpath
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from act_ci import github_store as store
from act_ci.config import Settings
from act_ci.db import Database, utc_now_iso
from act_ci.github import (
    SHA_RE,
    GitHubClient,
    GitHubError,
    GitHubRateLimited,
    PullRequestHead,
    full_name,
    parse_github_repo,
    pull_request_head,
    verify_webhook_signature,
)
from act_ci.models import ValidationApiError
from act_ci.security import SecretBox, SecretMasker
from act_ci.service import CiService

logger = logging.getLogger("act_ci.github")

PR_EVENT_NAME = "pull_request"
MIN_POLL_SECONDS = 15
STATUS_LOOP_SECONDS = 5.0
STATUS_MAX_ATTEMPTS = 6
APPROVER_NAME_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,64}$")
TOKEN_RE = re.compile(r"^[\x21-\x7e]{1,512}$")
MIN_WEBHOOK_SECRET_LEN = 16
MAX_WEBHOOK_SECRET_LEN = 256
DELIVERY_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
WEBHOOK_PR_ACTIONS = ("opened", "reopened", "synchronize")
WEBHOOK_PATH = "/api/v1/github/webhook"


class _AlreadyHandled(Exception):
    pass


def pr_group(pr_number: int) -> str:
    return f"pr-{pr_number}"


def _is_run_of_pr(db: Database, run_id: str, repo_id: int, pr_number: int) -> bool:
    commit = store.pr_commit_for_run_or_original(db, run_id)
    return (
        commit is not None
        and int(commit["repo_id"]) == repo_id
        and int(commit["pr_number"]) == pr_number
    )


def status_context(run: dict[str, Any], is_pr: bool) -> str:
    """``act-ci/<workflow>``, with ``pr/`` for PR runs so a PR run and a branch run of the
    same commit don't overwrite each other's result. A run of one job (ACT-26) reports as
    ``act-ci/<workflow>/<job>``, so it never replaces the whole workflow's result."""
    workflow = run.get("workflow_path")
    name = posixpath.basename(workflow) if workflow else "all"
    job = run.get("job_filter")
    if job:
        name = f"{name}/{job}"
    return f"act-ci/pr/{name}" if is_pr else f"act-ci/{name}"


def status_for_run(run: dict[str, Any]) -> tuple[str, str]:
    """Map a run's status to a GitHub commit status (state, description)."""
    status = run["status"]
    if status == "queued":
        return "pending", "Waiting in the Act-CI queue"
    if status == "running":
        return "pending", "Running in Act-CI"
    if status == "passed":
        return "success", "Passed in Act-CI"
    if status == "failed":
        code = run.get("exit_code")
        suffix = f" (exit code {code})" if isinstance(code, int) and code > 0 else ""
        return "failure", f"Failed in Act-CI{suffix}"
    if status == "timed_out":
        return "failure", "Timed out in Act-CI"
    if run.get("replaced_by_run_id"):
        return "error", "Cancelled: replaced by a newer Act-CI run"
    return "error", "Cancelled in Act-CI"


def clean_public_base_url(raw: str) -> str:
    value = (raw or "").strip().rstrip("/")
    if not value:
        return ""
    parsed = urlparse(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or any(ch.isspace() for ch in value)
        or len(value) > 512
    ):
        raise ValidationApiError(
            "Public address must be an http:// or https:// address like https://ci.example.com"
        )
    return value


def build_pr_event(commit: dict[str, Any], owner_repo: tuple[str, str] | None) -> dict[str, Any]:
    """A minimal pull_request event for act, so ``github.event`` and ``GITHUB_HEAD_REF`` work."""
    repo_name = full_name(owner_repo) if owner_repo else ""
    number = int(commit["pr_number"])
    return {
        "action": "synchronize",
        "number": number,
        "pull_request": {
            "number": number,
            "head": {
                "ref": commit.get("head_ref") or "",
                "sha": commit["head_sha"],
                "repo": {"full_name": commit.get("head_repo") or ""},
            },
            "base": {"ref": commit.get("base_ref") or "", "repo": {"full_name": repo_name}},
        },
        "repository": {"full_name": repo_name},
    }


class GitHubIntegration:
    def __init__(
        self,
        *,
        db: Database,
        secret_box: SecretBox,
        settings: Settings,
        service: CiService,
        client: GitHubClient | None = None,
    ) -> None:
        self.db = db
        self.secret_box = secret_box
        self.settings = settings
        self.service = service
        self.client = client or GitHubClient()
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = asyncio.Event()
        self._read_retry_at = 0.0
        self._status_retry_at = 0.0
        self._warned_urls: set[str] = set()

    # ---- Secrets ----

    def _decrypt(self, value: str) -> str:
        try:
            return self.secret_box.decrypt_str(value or "")
        except Exception:
            logger.error("A saved GitHub credential can't be decrypted; ignoring it")
            return ""

    def read_token(self) -> str:
        return self._decrypt(store.get_settings(self.db)["encrypted_read_token"])

    def status_token(self) -> str:
        return self._decrypt(store.get_settings(self.db)["encrypted_status_token"])

    def webhook_secret(self) -> str:
        return self._decrypt(store.get_settings(self.db)["encrypted_webhook_secret"])

    def masker(self) -> SecretMasker:
        return SecretMasker(github_secret_values(self.db, self.secret_box))

    # ---- Admin settings ----

    def settings_view(self) -> dict[str, Any]:
        row = store.get_settings(self.db)
        return {
            "has_read_token": bool(row["encrypted_read_token"]),
            "has_status_token": bool(row["encrypted_status_token"]),
            "webhook_enabled": bool(row["webhook_enabled"]),
            "has_webhook_secret": bool(row["encrypted_webhook_secret"]),
            "public_base_url": row["public_base_url"],
            "webhook_path": WEBHOOK_PATH,
            "poll_seconds": self.poll_seconds,
        }

    @staticmethod
    def _clean_token(value: str, label: str) -> str:
        token = (value or "").strip()
        if not TOKEN_RE.match(token):
            raise ValidationApiError(f"{label} must be a single token without spaces")
        return token

    def save_tokens_admin(
        self,
        *,
        read_token: str = "",
        clear_read_token: bool = False,
        status_token: str = "",
        clear_status_token: bool = False,
        public_base_url: str = "",
    ) -> None:
        fields: dict[str, Any] = {"public_base_url": clean_public_base_url(public_base_url)}
        if clear_read_token:
            fields["encrypted_read_token"] = ""
        elif read_token.strip():
            fields["encrypted_read_token"] = self.secret_box.encrypt_str(
                self._clean_token(read_token, "The pull request token")
            )
        if clear_status_token:
            fields["encrypted_status_token"] = ""
        elif status_token.strip():
            fields["encrypted_status_token"] = self.secret_box.encrypt_str(
                self._clean_token(status_token, "The commit status token")
            )
        store.update_settings(self.db, **fields)

    def save_webhook_admin(self, *, enabled: bool, secret: str = "") -> None:
        fields: dict[str, Any] = {}
        value = (secret or "").strip()
        if value:
            if not (MIN_WEBHOOK_SECRET_LEN <= len(value) <= MAX_WEBHOOK_SECRET_LEN) or any(
                ch.isspace() for ch in value
            ):
                raise ValidationApiError(
                    f"The webhook secret must be {MIN_WEBHOOK_SECRET_LEN} to "
                    f"{MAX_WEBHOOK_SECRET_LEN} characters without spaces"
                )
            fields["encrypted_webhook_secret"] = self.secret_box.encrypt_str(value)
        elif enabled and not store.get_settings(self.db)["encrypted_webhook_secret"]:
            raise ValidationApiError("Set a webhook secret before turning the webhook on")
        fields["webhook_enabled"] = 1 if enabled else 0
        store.update_settings(self.db, **fields)

    def set_repo_options_admin(
        self, repo_id: int, *, pr_auto_run: bool, post_statuses: bool
    ) -> dict[str, Any]:
        repo = self.db.get_repo_by_id(repo_id)
        if repo is None:
            raise ValidationApiError("Repository not found")
        if (pr_auto_run or post_statuses) and parse_github_repo(repo["git_url"]) is None:
            raise ValidationApiError(
                f"'{repo['name']}' isn't a github.com repository, so GitHub features can't be used"
            )
        return store.set_repo_settings(
            self.db, repo_id, pr_auto_run=pr_auto_run, post_statuses=post_statuses
        )

    # ---- PR commits ----

    def record_pr_head(
        self,
        repo: dict[str, Any],
        head: PullRequestHead,
        *,
        source: str,
        baseline: bool = False,
    ) -> str:
        """Handle one open PR head commit. Returns what happened, for logs and tests.

        Each (repository, PR, commit) is handled once, whoever finds it first (poll or webhook).
        Fork PRs never start here: they wait for an admin to approve the commit.
        """
        owner_repo = parse_github_repo(repo["git_url"])
        if owner_repo is None:
            return "not_github"
        repo_id = int(repo["id"])
        if store.pr_commit_exists(self.db, repo_id, head.number, head.head_sha):
            return "seen"
        is_fork = head.is_fork_of(owner_repo) or store.pr_was_fork(self.db, repo_id, head.number)
        common = {
            "repo_id": repo_id,
            "pr_number": head.number,
            "head_sha": head.head_sha,
            "head_ref": head.head_ref,
            "base_ref": head.base_ref,
            "head_repo": head.head_repo,
            "is_fork": is_fork,
            "source": source,
        }
        if baseline:
            store.add_pr_commit(self.db, state="skipped", **common)
            return "baseline"
        if is_fork:
            if not store.add_pr_commit(self.db, state="awaiting_approval", **common):
                return "seen"
            store.supersede_older_commits(self.db, repo_id, head.number, head.head_sha)
            logger.info(
                "Fork PR #%s in %s has a new commit %s waiting for approval",
                head.number,
                repo["name"],
                head.head_sha,
            )
            return "awaiting_approval"

        def claim(conn: sqlite3.Connection, run_row: dict[str, Any]) -> None:
            store.insert_pr_commit(conn, state="started", run_id=run_row["id"], **common)

        try:
            run = self._queue_pr_run(
                repo, head.number, head.head_sha, untrusted=False,
                triggered_by=f"github-pr ({source})", in_transaction=claim,
            )
        except sqlite3.IntegrityError:
            return "seen"
        store.supersede_older_commits(self.db, repo_id, head.number, head.head_sha)
        logger.info("Queued %s for PR #%s in %s", run["id"], head.number, repo["name"])
        return "started"

    def approve_commit_admin(self, commit_id: int, approved_by: str) -> dict[str, Any]:
        """Start one fork PR commit after an admin approved it. Approves only that commit."""
        name = " ".join((approved_by or "").split())
        if not APPROVER_NAME_RE.match(name):
            raise ValidationApiError("Enter your name (1 to 64 characters) to approve")
        commit = store.get_pr_commit(self.db, commit_id)
        if commit is None:
            raise ValidationApiError("That commit isn't waiting for approval")
        if commit["state"] != "awaiting_approval":
            raise ValidationApiError(
                f"Commit {commit['head_sha'][:12]} can't be approved: it's {commit['state'].replace('_', ' ')}"
            )
        repo = self.db.get_repo_by_id(int(commit["repo_id"]))
        if repo is None:
            raise ValidationApiError("Repository not found")
        approved_at = utc_now_iso()

        def approve(conn: sqlite3.Connection, run_row: dict[str, Any]) -> None:
            cur = conn.execute(
                """
                UPDATE github_pr_commits
                SET state = 'approved', run_id = ?, approved_by = ?, approved_at = ?, updated_at = ?
                WHERE id = ? AND state = 'awaiting_approval'
                """,
                (run_row["id"], name, approved_at, approved_at, commit_id),
            )
            if cur.rowcount != 1:
                raise _AlreadyHandled()

        try:
            run = self._queue_pr_run(
                repo, int(commit["pr_number"]), commit["head_sha"], untrusted=True,
                triggered_by=f"github-fork-pr (approved by {name})", in_transaction=approve,
            )
        except _AlreadyHandled:
            raise ValidationApiError("That commit was already approved or replaced") from None
        logger.info(
            "%s approved fork PR #%s commit %s in %s; queued %s",
            name, commit["pr_number"], commit["head_sha"], repo["name"], run["id"],
        )
        return run

    def _queue_pr_run(
        self,
        repo: dict[str, Any],
        pr_number: int,
        head_sha: str,
        *,
        untrusted: bool,
        triggered_by: str,
        in_transaction: Any,
    ) -> dict[str, Any]:
        """Queue a run of exactly ``head_sha``, replacing older runs of the same PR."""
        if not SHA_RE.match(head_sha):
            raise ValidationApiError("Invalid commit SHA")
        ram_mb, ram_src, cpus, cpu_src = self.service._resolve_run_limits(
            repo_row=repo, workflow_path=None, req_ram_mb=None, req_cpus=None
        )
        allow_dind = (not untrusted) and bool(
            self.settings.allow_dind_jobs and repo.get("allow_dind")
        )
        run_row, replaced = self.db.create_run_and_cancel_outdated(
            repo_id=int(repo["id"]),
            repo_name=repo["name"],
            requested_ref=head_sha,
            workflow_path=None,
            event_name=PR_EVENT_NAME,
            is_private=False,
            has_overlay=False,
            has_replacement_workflow=False,
            encrypted_payload="",
            callback_url=None,
            triggered_by=triggered_by,
            run_group=pr_group(pr_number),
            cancel_outdated=True,
            # Only this PR's own runs: a branch named pr-<n> (ACT-25) or a request that picked
            # the same group keeps its runs.
            may_cancel=lambda old: _is_run_of_pr(self.db, old["id"], int(repo["id"]), pr_number),
            requested_ram_mb=ram_mb,
            requested_cpus=cpus,
            ram_limit_source=ram_src,
            cpu_limit_source=cpu_src,
            allow_dind=allow_dind,
            in_transaction=in_transaction,
        )
        svc = self.service
        for old in replaced:
            if old["status"] == "running" and svc.on_run_cancel_requested:
                svc.on_run_cancel_requested(old["id"])
            elif (
                old["status"] == "cancelled"
                and old.get("callback_url")
                and svc.on_run_cancelled_immediately
            ):
                svc.on_run_cancelled_immediately(old["callback_url"], old["id"], "cancelled")
        if svc.on_run_enqueued:
            svc.on_run_enqueued()
        return run_row

    # ---- Polling (ACT-2) ----

    @property
    def poll_seconds(self) -> int:
        return max(MIN_POLL_SECONDS, int(getattr(self.settings, "github_poll_seconds", 60)))

    async def poll_once(self) -> dict[str, str]:
        """Check every opted-in repository for new PR head commits once.

        Returns {repo name: result}. Errors are logged and never raised.
        """
        results: dict[str, str] = {}
        repos = store.list_auto_run_repos(self.db)
        if not repos:
            return results
        if time.time() < self._read_retry_at:
            return {r["name"]: "rate_limited" for r in repos}
        token = self.read_token()
        masker = self.masker()
        for repo in repos:
            owner_repo = parse_github_repo(repo["git_url"])
            if owner_repo is None:
                results[repo["name"]] = "not_github"
                continue
            try:
                heads, complete = await self.client.list_open_pulls(owner_repo, token)
            except GitHubRateLimited as exc:
                self._read_retry_at = exc.retry_at
                logger.warning(
                    "GitHub rate limit reached; checking pull requests again in %ds",
                    max(0, int(exc.retry_at - time.time())),
                )
                results[repo["name"]] = "rate_limited"
                break
            except GitHubError as exc:
                logger.warning(
                    "Could not list pull requests of %s: %s", repo["name"], masker.mask(str(exc))
                )
                results[repo["name"]] = "error"
                continue
            baseline = not bool(repo.get("pr_baseline_done"))
            outcome = "ok"
            for head in heads:
                try:
                    self.record_pr_head(repo, head, source="poll", baseline=baseline)
                except Exception as exc:
                    outcome = "partial"
                    logger.warning(
                        "Could not handle PR #%s of %s: %s",
                        head.number, repo["name"], masker.mask(str(exc)),
                    )
            if complete:
                store.close_prs(self.db, int(repo["id"]), keep_open=[h.number for h in heads])
                if baseline and outcome == "ok":
                    store.mark_baseline_done(self.db, int(repo["id"]))
            results[repo["name"]] = "baseline" if baseline else outcome
        return results

    # ---- Webhooks (ACT-4) ----

    def webhook_enabled(self) -> bool:
        row = store.get_settings(self.db)
        return bool(row["webhook_enabled"] and row["encrypted_webhook_secret"])

    def check_webhook_signature(self, body: bytes, signature: str | None) -> bool:
        return verify_webhook_signature(self.webhook_secret(), body, signature)

    def handle_webhook_event(
        self, event: str, delivery_id: str | None, body: bytes
    ) -> dict[str, Any]:
        """Process a webhook whose signature was already checked."""
        delivery = delivery_id if delivery_id and DELIVERY_ID_RE.match(delivery_id) else None
        if delivery and store.delivery_seen(self.db, delivery):
            return {"result": "duplicate_delivery"}
        if event == "ping":
            result: dict[str, Any] = {"result": "pong"}
        elif event != "pull_request":
            result = {"result": "ignored_event"}
        else:
            result = self._handle_pull_request_event(body)
        if delivery:
            store.record_delivery(self.db, delivery)
        return result

    def _handle_pull_request_event(self, body: bytes) -> dict[str, Any]:
        try:
            payload = json.loads(body)
        except ValueError:
            return {"result": "invalid_payload"}
        if not isinstance(payload, dict):
            return {"result": "invalid_payload"}
        action = payload.get("action")
        repository = payload.get("repository")
        repo_full = repository.get("full_name") if isinstance(repository, dict) else None
        if not isinstance(repo_full, str):
            return {"result": "invalid_payload"}
        matches = [
            r
            for r in store.list_auto_run_repos(self.db)
            if (owner_repo := parse_github_repo(r["git_url"])) is not None
            and full_name(owner_repo).lower() == repo_full.lower()
        ]
        if not matches:
            return {"result": "repository_not_enabled"}
        head = pull_request_head(payload.get("pull_request"))
        if head is None:
            return {"result": "invalid_payload"}
        outcomes: dict[str, str] = {}
        for repo in matches:
            try:
                if action == "closed":
                    store.close_prs(self.db, int(repo["id"]), pr_number=head.number)
                    outcomes[repo["name"]] = "closed"
                elif action in WEBHOOK_PR_ACTIONS:
                    outcomes[repo["name"]] = self.record_pr_head(repo, head, source="webhook")
                else:
                    outcomes[repo["name"]] = "ignored_action"
            except Exception as exc:
                # The next check of open pull requests picks the commit up again.
                outcomes[repo["name"]] = "error"
                logger.warning(
                    "Could not handle a webhook for PR #%s of %s: %s",
                    head.number, repo["name"], self.masker().mask(str(exc)),
                )
        return {"result": "ok", "repos": outcomes}

    # ---- Commit statuses (ACT-5) ----

    async def publish_statuses_once(self) -> int:
        """Post commit statuses that changed. Returns how many were posted."""
        if time.time() < self._status_retry_at:
            return 0
        candidates = store.list_status_candidates(self.db)
        if not candidates:
            return 0
        token = self.status_token()
        settings_row = store.get_settings(self.db)
        base_url = settings_row["public_base_url"]
        masker = self.masker()
        repos: dict[int, dict[str, Any] | None] = {}
        posted = 0
        now = datetime.now(timezone.utc)
        for run in candidates:
            repo_id = int(run["repo_id"])
            if repo_id not in repos:
                repos[repo_id] = self.db.get_repo_by_id(repo_id)
            repo = repos[repo_id]
            owner_repo = parse_github_repo(repo["git_url"]) if repo else None
            sha = (run.get("commit_sha") or run.get("pr_head_sha") or "").lower()
            is_pr = run.get("pr_number") is not None
            context = status_context(run, is_pr)
            terminal = run["status"] not in ("queued", "running")
            key = {
                "repo_id": repo_id,
                "commit_sha": sha,
                "context": context,
                "run_created_at": run["created_at"],
            }
            if owner_repo is None or not token:
                # Nothing to post to; stop looking at this run once it's finished.
                if terminal:
                    store.upsert_commit_status(self.db, run["id"], done=1, **key)
                continue
            if not SHA_RE.match(sha):
                if terminal:
                    store.upsert_commit_status(
                        self.db, run["id"], done=1, last_error="No commit to report on", **key
                    )
                continue
            next_at = run.get("next_attempt_at")
            if next_at and next_at > utc_now_iso():
                continue
            state, description = status_for_run(run)
            if run.get("posted_state") == state and run.get("cs_context") == context:
                if terminal:
                    store.upsert_commit_status(self.db, run["id"], done=1, **key)
                continue
            if store.newer_status_exists(self.db, run_id=run["id"], **key):
                store.upsert_commit_status(self.db, run["id"], done=1, **key)
                continue
            store.upsert_commit_status(self.db, run["id"], **key)
            target_url = f"{base_url}/runs/{run['id']}" if base_url else None
            try:
                await self.client.create_commit_status(
                    owner_repo,
                    sha,
                    token,
                    state=state,
                    context=context,
                    description=f"{description} · {run['id']}",
                    target_url=target_url,
                )
            except GitHubError as exc:
                attempts = int(run.get("attempts") or 0) + 1
                if isinstance(exc, GitHubRateLimited):
                    self._status_retry_at = exc.retry_at
                delay = min(3600, 30 * (2 ** (attempts - 1)))
                store.upsert_commit_status(
                    self.db,
                    run["id"],
                    attempts=attempts,
                    done=1 if attempts >= STATUS_MAX_ATTEMPTS else 0,
                    next_attempt_at=(now + timedelta(seconds=delay)).strftime(
                        "%Y-%m-%dT%H:%M:%S.%fZ"
                    ),
                    last_error=masker.mask(str(exc))[:500],
                    **key,
                )
                logger.warning(
                    "Could not post the commit status of %s: %s", run["id"], masker.mask(str(exc))
                )
                if isinstance(exc, GitHubRateLimited):
                    break
                continue
            posted += 1
            store.upsert_commit_status(
                self.db,
                run["id"],
                posted_state=state,
                attempts=0,
                next_attempt_at=None,
                last_error=None,
                done=1 if terminal else 0,
                **key,
            )
        return posted

    # ---- Background loops ----

    async def _loop(self, name: str, interval: float, step: Any) -> None:
        while not self._stop.is_set():
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("GitHub %s loop error; trying again later", name)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=interval)

    async def start(self) -> None:
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(
                self._loop("poll", self.poll_seconds, self.poll_once), name="act-ci-github-poll"
            ),
            asyncio.create_task(
                self._loop("status", STATUS_LOOP_SECONDS, self.publish_statuses_once),
                name="act-ci-github-status",
            ),
        ]

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks = []


def github_secret_values(db: Database, secret_box: SecretBox) -> list[str]:
    """Every saved GitHub credential, so logs can mask them."""
    try:
        row = store.get_settings(db)
    except sqlite3.Error:
        return []
    values = []
    for key in ("encrypted_read_token", "encrypted_status_token", "encrypted_webhook_secret"):
        try:
            value = secret_box.decrypt_str(row[key] or "")
        except Exception:
            continue
        if value:
            values.append(value)
    return values
