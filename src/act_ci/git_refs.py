"""The Git server's own refs, as ``git ls-remote origin HEAD refs/heads/* refs/tags/*`` lists them.

Secrets marked default branch only (ACT-32) and the dependency cache's default branch entries
(ACT-11) both go only to the latest commit of the default branch. Both use this module to decide
that, so the rule is the same for both. The ref a run asked for is never trusted: only what the
Git server reports just after checkout counts.
"""

from __future__ import annotations

import re

SHA_RE = re.compile(r"[0-9a-f]{40,64}")


def parse_remote_refs(remote_refs: str) -> dict[str, str]:
    """``{ref name: commit}`` from ``git ls-remote`` output. Lines that don't parse are skipped."""
    refs: dict[str, str] = {}
    for line in remote_refs.splitlines():
        sha, tab, name = line.partition("\t")
        name = name.strip()
        if tab and name and SHA_RE.fullmatch(sha):
            refs.setdefault(name, sha)
    return refs


def default_branch_sha(remote_refs: str) -> str | None:
    """The commit the Git server's HEAD (its default branch) points to, or None."""
    return parse_remote_refs(remote_refs).get("HEAD")


def is_default_branch_head(remote_refs: str, commit_sha: str) -> bool:
    """True only if ``commit_sha`` is the latest commit of the Git server's default branch."""
    return bool(SHA_RE.fullmatch(commit_sha)) and default_branch_sha(remote_refs) == commit_sha
