"""Secrets that only runs of the repository's default branch get.

Admins mark a secret "default branch only" on the Repos page. A run gets it only if the commit it
checked out is the latest commit on the default branch, as the Git server itself reports it with
``git ls-remote``. The ref someone asked for is never trusted, and runs with an overlay or a
replacement workflow never get these secrets, because their code isn't exactly that commit.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field

from act_ci.git_refs import default_branch_sha, is_default_branch_head

__all__ = ["RunSecrets", "choose_run_secrets", "default_branch_only_keys", "default_branch_sha"]


def default_branch_only_keys(repo_row: dict[str, object]) -> set[str]:
    raw = repo_row.get("default_branch_secret_keys_json") or "[]"
    try:
        keys = json.loads(str(raw))
    except ValueError:
        keys = []
    return {k for k in keys if isinstance(k, str)} if isinstance(keys, list) else set()


@dataclass
class RunSecrets:
    given: dict[str, str]
    withheld: list[str] = field(default_factory=list)
    reason: str = ""


def choose_run_secrets(
    secrets: dict[str, str],
    default_branch_only: Iterable[str],
    *,
    remote_refs: str,
    commit_sha: str,
    changed: bool,
) -> RunSecrets:
    """Decide which secrets a run gets.

    ``changed`` means the run uses an overlay or a replacement workflow.
    """
    protected = sorted(set(default_branch_only) & secrets.keys())
    if not protected:
        return RunSecrets(given=dict(secrets))
    if changed:
        reason = "the run uses an overlay or a replacement workflow"
    else:
        if default_branch_sha(remote_refs) is None:
            reason = "the Git server's default branch couldn't be read"
        elif not is_default_branch_head(remote_refs, commit_sha):
            reason = (
                f"commit {commit_sha} isn't the latest commit on the default branch "
                "on the Git server"
            )
        else:
            return RunSecrets(given=dict(secrets))
    given = {k: v for k, v in secrets.items() if k not in protected}
    return RunSecrets(given=given, withheld=protected, reason=reason)
