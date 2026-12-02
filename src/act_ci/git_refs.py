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


def is_branch_head(remote_refs: str, commit_sha: str) -> bool:
    """True if ``commit_sha`` is the latest commit of a branch (``refs/heads/*``) on the Git
    server, such as a fork pull request commit after a fast-forward merge."""
    sha = commit_sha.strip().lower()
    return bool(SHA_RE.fullmatch(sha)) and any(
        name.startswith("refs/heads/") and value == sha
        for name, value in parse_remote_refs(remote_refs).items()
    )


def default_branch_sha(remote_refs: str) -> str | None:
    """The commit the Git server's HEAD (its default branch) points to, or None."""
    return parse_remote_refs(remote_refs).get("HEAD")


def is_default_branch_head(remote_refs: str, commit_sha: str) -> bool:
    """True only if ``commit_sha`` is the latest commit of the Git server's default branch."""
    return bool(SHA_RE.fullmatch(commit_sha)) and default_branch_sha(remote_refs) == commit_sha


_REF_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f:*?\[\\]")


def unsafe_ref_reason(ref: str) -> str | None:
    """Why ``ref`` can't be fetched as asked, or None.

    The ref becomes an argument of ``git fetch origin <ref>``, where it's read as a refspec:
    a leading ``+`` forces an update, ``src:dst`` writes a local ref and ``*`` matches many
    refs (such as ``refs/pull/*/head``). Following git's ref name rules
    (git check-ref-format), it also refuses ``..``, ``@{``, ``?``, ``[``, ``\\``, spaces
    and control characters. ``+`` inside a name (``feat+x``) is a valid branch name and fine.
    """
    if ref.startswith("+"):
        return "a ref can't start with '+'"
    if _REF_FORBIDDEN_RE.search(ref):
        return "a ref can't contain ':', '*', '?', '[', '\\', spaces or control characters"
    if ".." in ref or "@{" in ref:
        return "a ref can't contain '..' or '@{'"
    return None
