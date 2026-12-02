"""Checks Act-CI makes before running code from a fork pull request.

Fork runs get no secrets, no clone credential and no Docker socket (see runner.py). These checks
close the ways a fork could ask act for more:

- ``.actrc`` in the repository: act reads extra command-line flags from it (for example
  ``--privileged``, ``--bind`` or a Docker socket). It's deleted, and act runs from an empty
  folder.
- Symbolic links pointing outside the checkout: act reads workflow and action files on
  Act-CI's own computer, so a link could expose Act-CI's files in error messages.
- Workflow settings that give job containers more access: ``container.options``,
  ``container.volumes``, the same keys on ``services``, and reusable workflows from other
  repositories (which Act-CI can't check). Local reusable workflows must name exactly a
  workflow file that was checked.
- Workflow YAML that act (Go's yaml.v3) could read differently from this check (PyYAML): YAML
  tags such as ``!!binary``, keys that aren't text, merge keys and repeated keys (see
  workflow_yaml.py), and expressions used as keys (act evaluates them).

Anything Act-CI can't read or check is refused, never allowed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from act_ci.workflow_yaml import WorkflowRefused, load_workflow_yaml

MAX_WORKFLOW_FILE_BYTES = 1024 * 1024
RISKY_CONTAINER_KEYS = frozenset({"options", "volumes"})
WORKFLOW_SUFFIXES = (".yml", ".yaml")
LOCAL_REUSABLE_PREFIX = "./.github/workflows/"


class UntrustedCodeRefused(WorkflowRefused):
    """The fork's code asks for something an untrusted run can't have."""


def prepare_untrusted_workspace(workspace_dir: Path) -> None:
    """Make a fork checkout safe to hand to act, or raise ``UntrustedCodeRefused``."""
    actrc = workspace_dir / ".actrc"
    if actrc.is_symlink() or actrc.is_file():
        actrc.unlink()
    elif actrc.exists():
        raise UntrustedCodeRefused(".actrc in the pull request isn't a regular file")
    check_symlinks(workspace_dir)
    check_workflows(workspace_dir)


def check_symlinks(workspace_dir: Path) -> None:
    ws_real = workspace_dir.resolve()
    for root, dirs, files in os.walk(workspace_dir, followlinks=False):
        root_path = Path(root)
        if root_path == workspace_dir and ".git" in dirs:
            dirs.remove(".git")
        for name in [*dirs, *files]:
            path = root_path / name
            if not path.is_symlink():
                continue
            rel = path.relative_to(workspace_dir).as_posix()
            try:
                target = os.readlink(path)
                resolved = path.resolve()
            except (OSError, RuntimeError):
                raise UntrustedCodeRefused(f"Can't check the symbolic link {rel}") from None
            if os.path.isabs(target) or (
                resolved != ws_real and ws_real not in resolved.parents
            ):
                raise UntrustedCodeRefused(
                    f"The symbolic link {rel} points outside the repository"
                )


def _load_yaml_strict(text: str) -> Any:
    """Parse YAML the way act reads it, refusing anything the two could read differently."""
    try:
        return load_workflow_yaml(text)
    except WorkflowRefused as exc:
        raise UntrustedCodeRefused(str(exc)) from None


def _check_keys(value: Any, where: str) -> None:
    """act evaluates expressions in mapping keys (and ``${{ insert }}`` merges a mapping in)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if "${{" in key:
                    raise UntrustedCodeRefused(f"{where} uses an expression as a key")
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def _check_container_spec(value: Any, where: str) -> None:
    if value is None:
        return
    if isinstance(value, str):
        if "${{" in value:
            raise UntrustedCodeRefused(f"{where} is set by an expression")
        return
    if not isinstance(value, dict):
        raise UntrustedCodeRefused(f"{where} has an unexpected form")
    risky = sorted(str(k) for k in value if k in RISKY_CONTAINER_KEYS)
    if risky:
        raise UntrustedCodeRefused(f"{where} sets {', '.join(risky)}")


def check_workflow_document(
    doc: Any, rel: str, local_uses: list[tuple[str, str]] | None = None
) -> None:
    """Check one parsed workflow. Local reusable workflows it calls are added to ``local_uses``
    as (calling file, called path) so the caller can check they name a checked file."""
    if doc is None:
        return
    if not isinstance(doc, dict):
        raise UntrustedCodeRefused(f"{rel} isn't a workflow")
    _check_keys(doc, rel)
    jobs = doc.get("jobs")
    if jobs is None:
        return
    if not isinstance(jobs, dict):
        raise UntrustedCodeRefused(f"{rel}: jobs has an unexpected form")
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            raise UntrustedCodeRefused(f"{rel}: job {job_id!r} has an unexpected form")
        uses = job.get("uses")
        if uses is not None and (
            not isinstance(uses, str)
            or not uses.startswith(LOCAL_REUSABLE_PREFIX)
            or ".." in uses
        ):
            raise UntrustedCodeRefused(
                f"{rel}: job {job_id!r} calls a reusable workflow from outside this repository"
            )
        if uses is not None and local_uses is not None:
            local_uses.append((rel, uses))
        _check_container_spec(job.get("container"), f"{rel}: job {job_id!r} container")
        services = job.get("services")
        if services is None:
            continue
        if not isinstance(services, dict):
            raise UntrustedCodeRefused(f"{rel}: job {job_id!r} services has an unexpected form")
        for service_id, spec in services.items():
            if not isinstance(spec, dict):
                raise UntrustedCodeRefused(
                    f"{rel}: job {job_id!r} service {service_id!r} has an unexpected form"
                )
            _check_container_spec(spec, f"{rel}: job {job_id!r} service {service_id!r}")


def check_workflows(workspace_dir: Path) -> None:
    for parent in (workspace_dir / ".github", workspace_dir / ".github" / "workflows"):
        if parent.is_symlink():
            raise UntrustedCodeRefused(f"{parent.relative_to(workspace_dir)} is a symbolic link")
    wf_dir = workspace_dir / ".github" / "workflows"
    if not wf_dir.is_dir():
        return
    checked: set[str] = set()
    local_uses: list[tuple[str, str]] = []
    for root, dirs, files in os.walk(wf_dir, followlinks=False):
        for name in sorted([*dirs, *files]):
            path = Path(root) / name
            rel = path.relative_to(workspace_dir).as_posix()
            if path.is_symlink():
                raise UntrustedCodeRefused(f"{rel} is a symbolic link")
            if not name.endswith(WORKFLOW_SUFFIXES) or not path.is_file():
                continue
            if path.stat().st_size > MAX_WORKFLOW_FILE_BYTES:
                raise UntrustedCodeRefused(f"{rel} is too large to check")
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                raise UntrustedCodeRefused(f"Can't read {rel}") from None
            try:
                doc = _load_yaml_strict(text)
            except UntrustedCodeRefused as exc:
                raise UntrustedCodeRefused(f"{rel}: {exc}") from None
            check_workflow_document(doc, rel, local_uses)
            checked.add(rel)
    # A local reusable workflow must name exactly a file checked above, so act can't read a
    # file this check skipped (such as ``inner.yml@v1``).
    for rel, uses in local_uses:
        if uses[len("./") :] not in checked:
            raise UntrustedCodeRefused(
                f"{rel} calls {uses!r}, which isn't a workflow file Act-CI checked"
            )
