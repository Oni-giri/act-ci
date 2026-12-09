"""Reuse a recent passing result for an identical run (ACT-8).

Opt-in per repository. A run reuses an earlier result only when everything that affects it
matches. All of it goes into one keyed hash (HMAC-SHA256), so secrets, overlays and workflow
text are never stored in clear.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

REUSE_KEY_VERSION = "act-ci-reuse-v2"
MAX_REUSE_HOURS = 168  # 7 days
# Events that usually deploy or publish something.
DEPLOYMENT_EVENTS = frozenset({"deployment", "deployment_status", "release"})
# A job with an environment is a deployment in GitHub's terms. This also matches other
# "environment:" keys; that only turns reuse off, which is the safe side.
_ENVIRONMENT_RE = re.compile(r"^\s*environment\s*:", re.MULTILINE)
_DEPLOY_WORDS_RE = re.compile(r"deploy|release|publish", re.IGNORECASE)
_TOP_LEVEL_NAME_RE = re.compile(r"^name\s*:(.*)$", re.MULTILINE)
_ACT_VERSION_RE = re.compile(r"version\s+v?(\d+\.\d+\.\d+[0-9A-Za-z.+-]*)")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
MAX_WORKFLOW_FILES = 200
MAX_WORKFLOW_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ReuseInputs:
    """Everything that can change a run's result. Two runs reuse only if all of it matches."""

    act_ci_version: str
    repo_id: int
    git_url: str
    commit_sha: str
    workflow_path: str | None
    workflow_arg: str | None
    event_name: str | None
    job: str | None
    overlay: dict[str, str]
    replacement_workflow: str | None
    secrets: dict[str, str]
    default_image: str
    image_id: str
    platform_labels: tuple[str, ...]
    act_version: str
    ram_mb: int | None
    cpus: float | None
    budgets_enabled: bool
    allow_dind: bool
    concurrent_jobs: int
    artifact_server: bool
    timeout_seconds: int
    is_private: bool
    # Added with the features merged after ACT-8. ``secrets`` holds only the secrets the run
    # really gets, so withholding default branch only secrets (ACT-32) changes the key too.
    job_firewall: bool = False  # the slot's sidecar blocks private networks (ACT-30)
    allowed_networks: tuple[str, ...] = ()  # the run's exceptions (ACT-30)
    pull_request: tuple[tuple[str, str], ...] = ()  # PR number, refs and head repo (ACT-2)
    untrusted: bool = False  # a fork PR run (ACT-3); these never reuse or get reused
    cache_read_scopes: tuple[str, ...] = ()  # dependency cache entries it reads (ACT-11)
    cache_save_scope: str | None = None  # where it saves them, if it can (ACT-11)


def compute_reuse_key(secret: bytes, inputs: ReuseInputs) -> str:
    """Keyed hash of the inputs. Without the server's key it can't be checked or reversed."""
    canonical = json.dumps(
        {"v": REUSE_KEY_VERSION, **asdict(inputs)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hmac.new(secret, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def reuse_cutoff_iso(hours: int, now: datetime | None = None) -> str:
    """Oldest finish time a reusable run can have, in the database's timestamp format."""
    current = now or datetime.now(timezone.utc)
    return (current - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def validate_reuse_hours(value: object) -> int:
    """0 turns reuse off; otherwise how many hours a passing result can be reused for."""
    if value is None or isinstance(value, bool):
        raise ValueError("Reuse hours must be a whole number")
    if isinstance(value, str):
        value = value.strip() or "0"
    try:
        hours = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError("Reuse hours must be a whole number") from exc
    if isinstance(value, float) and value != hours:
        raise ValueError("Reuse hours must be a whole number")
    if not 0 <= hours <= MAX_REUSE_HOURS:
        raise ValueError(f"Reuse hours must be between 0 (off) and {MAX_REUSE_HOURS}")
    return hours


def parse_act_version(output: str) -> str | None:
    match = _ACT_VERSION_RE.search(output or "")
    return match.group(1) if match else None


def parse_image_id(output: str) -> str | None:
    """The image ID from ``docker image inspect --format '{{.Id}}'``, if exactly one."""
    ids = set(_IMAGE_ID_RE.findall(output or ""))
    return ids.pop() if len(ids) == 1 else None


def read_workflow_texts(workspace_dir: Path, workflow_arg: str | None) -> dict[str, str] | None:
    """Read the workflow files act would load. None if they can't be read safely.

    act reads ``.github/workflows`` (including subfolders) unless ``-W`` names a file or folder.
    Symlinks are never followed, because the checkout comes from the repository.
    """
    root = workspace_dir.resolve()
    target = workspace_dir / (workflow_arg or ".github/workflows")
    if target.is_symlink():
        return None
    try:
        resolved = target.resolve()
    except OSError:
        return None
    if resolved != root and root not in resolved.parents:
        return None
    files: list[Path] = []
    if target.is_file():
        files.append(target)
    elif target.is_dir():
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            current = Path(dirpath)
            if any((current / d).is_symlink() for d in dirnames):
                return None
            for name in filenames:
                path = current / name
                if path.is_symlink():
                    return None
                if name.endswith((".yml", ".yaml")):
                    files.append(path)
    else:
        return {}
    if len(files) > MAX_WORKFLOW_FILES:
        return None
    texts: dict[str, str] = {}
    for path in sorted(files):
        try:
            if path.stat().st_size > MAX_WORKFLOW_BYTES:
                return None
            texts[path.relative_to(workspace_dir).as_posix()] = path.read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return None
    return texts


def deployment_reason(event_name: str | None, workflows: dict[str, str] | None) -> str | None:
    """Why a run looks like a deployment (results are never reused for those), or None."""
    if workflows is None:
        return "the workflow files couldn't be read safely"
    if event_name and event_name.lower() in DEPLOYMENT_EVENTS:
        return f"the '{event_name}' event is used for deployments"
    for path, text in workflows.items():
        if _DEPLOY_WORDS_RE.search(path):
            return f"{path} looks like a deployment or release workflow"
        for name in _TOP_LEVEL_NAME_RE.findall(text):
            if _DEPLOY_WORDS_RE.search(name):
                return f"{path} looks like a deployment or release workflow"
        if _ENVIRONMENT_RE.search(text):
            return f"{path} uses a deployment environment"
    return None
