"""Checks for runs whose jobs get no Docker access ("Docker off", ACT-31).

Jobs of such runs get no Docker socket and stay behind the job firewall (ACT-30). A workflow
could still ask act for more access for its job and service containers, so before act starts
(after overlay files and a replacement workflow are written) Act-CI refuses:

- ``container.options`` and ``services.<id>.options`` with any Docker option outside a short
  list of harmless ones (memory, CPU, ``--shm-size``, ``-e``, ``--user``, ``--tmpfs`` not over
  a system folder, ...). ``--privileged``, ``--cap-add``, ``--network``, ``--pid``,
  ``--device``, ``--security-opt``, ``--userns``, ``-v``/``--mount`` and the rest are refused.
- ``volumes`` that mount a folder of the Docker host (such as its Docker socket or data
  folder). Named and anonymous volumes are fine.
- Expressions where they could add options: in ``options``, ``volumes``, keys, and a
  ``container`` or service given as one expression (``${{ matrix.container }}`` can hold
  options).
- Reusable workflows from other repositories, which Act-CI can't check.
- Flags in the repository's ``.actrc`` (act reads it as extra command-line flags) other than a
  few harmless ones such as ``-P``, ``--env``, ``--var`` and ``--container-architecture``.

YAML that act could read differently is refused as for fork runs (see workflow_yaml.py).
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
from pathlib import Path
from typing import Any

from act_ci.workflow_yaml import WorkflowRefused, load_workflow_yaml

MAX_WORKFLOW_FILE_BYTES = 1024 * 1024
MAX_ACTRC_BYTES = 64 * 1024
WORKFLOW_SUFFIXES = (".yml", ".yaml")
DEFAULT_WORKFLOWS_DIR = ".github/workflows"

# Docker options with a value that only change limits or what runs inside the container.
OPTIONS_WITH_VALUE = frozenset(
    {
        "--shm-size", "--memory", "-m", "--memory-swap", "--memory-reservation",
        "--memory-swappiness", "--cpus", "--cpu-shares", "-c", "--cpuset-cpus",
        "--cpuset-mems", "--cpu-period", "--cpu-quota", "--blkio-weight", "--pids-limit",
        "--ulimit", "-e", "--env", "--user", "-u", "--workdir", "-w", "--hostname", "-h",
        "--domainname", "--tmpfs", "--label", "-l", "--entrypoint", "--health-cmd",
        "--health-interval", "--health-retries", "--health-timeout", "--health-start-period",
        "--health-start-interval", "--stop-signal", "--stop-timeout", "--add-host", "--dns",
        "--dns-search", "--dns-option", "--expose", "--platform",
    }
)
OPTIONS_WITHOUT_VALUE = frozenset({"--init", "--read-only", "--no-healthcheck"})
# Folders a tmpfs mustn't cover, even inside the job container.
SYSTEM_FOLDERS = ("/proc", "/sys", "/dev", "/run", "/var/run")
NAMED_VOLUME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")

# .actrc flags (act's own) that don't give jobs more access or read files outside the run.
ACTRC_FLAGS_WITH_VALUE = frozenset(
    {
        "-P", "--platform", "--env", "--var", "--input", "--defaultbranch",
        "--container-architecture", "--matrix", "--remote-name",
    }
)
ACTRC_FLAGS_WITHOUT_VALUE = frozenset(
    {
        "-v", "--verbose", "-q", "--quiet", "--json", "--use-gitignore", "--no-recurse",
        "--action-offline-mode", "--log-prefix-job-id", "--no-skip-checkout", "--detect-event",
        "--strict", "--pull", "--rebuild",
    }
)


class DockerAccessRefused(WorkflowRefused):
    """The workflow asks for Docker access this run doesn't have."""


def check_docker_off_workspace(workspace_dir: Path, workflow_arg: str | None) -> None:
    """Raise ``DockerAccessRefused`` if what act will read asks for more Docker access."""
    check_actrc(workspace_dir / ".actrc")
    start = workflow_arg or DEFAULT_WORKFLOWS_DIR
    pending: list[str] = []
    start_path = workspace_dir / start
    if start_path.is_dir():
        for root, dirs, files in os.walk(start_path, followlinks=False):
            dirs.sort()
            for name in sorted(files):
                if name.endswith(WORKFLOW_SUFFIXES):
                    pending.append((Path(root) / name).relative_to(workspace_dir).as_posix())
    elif start_path.exists():
        pending.append(posixpath.normpath(start))
    checked: set[str] = set()
    while pending:
        rel = pending.pop(0)
        if rel in checked:
            continue
        checked.add(rel)
        local_uses: list[str] = []
        check_workflow_document(_read_workflow(workspace_dir, rel), rel, local_uses)
        for uses in local_uses:
            # act reads the path as written; also check it without an @ref, in case.
            for candidate in {uses[2:], uses[2:].split("@", 1)[0]}:
                path = workspace_dir / candidate
                if candidate and path.is_file():
                    pending.append(posixpath.normpath(candidate))


def _read_workflow(workspace_dir: Path, rel: str) -> Any:
    path = workspace_dir / rel
    try:
        if path.stat().st_size > MAX_WORKFLOW_FILE_BYTES:
            raise DockerAccessRefused(f"{rel} is too large to check")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise DockerAccessRefused(f"Can't read {rel}") from None
    try:
        return load_workflow_yaml(text)
    except WorkflowRefused as exc:
        raise DockerAccessRefused(f"{rel}: {exc}") from None


def check_workflow_document(doc: Any, rel: str, local_uses: list[str] | None = None) -> None:
    if doc is None:
        return
    if not isinstance(doc, dict):
        raise DockerAccessRefused(f"{rel} isn't a workflow")
    jobs = doc.get("jobs")
    if jobs is None:
        return
    if not isinstance(jobs, dict):
        raise DockerAccessRefused(f"{rel}: jobs has an unexpected form")
    for job_id, job in jobs.items():
        where = f"{rel}: job {job_id!r}"
        if not isinstance(job, dict):
            raise DockerAccessRefused(f"{where} has an unexpected form")
        uses = job.get("uses")
        if uses is not None:
            if not isinstance(uses, str) or not uses.startswith("./") or "${{" in uses:
                raise DockerAccessRefused(
                    f"{where} calls a reusable workflow from another repository, which "
                    "Act-CI can't check"
                )
            if local_uses is not None:
                local_uses.append(uses)
        _check_container(job.get("container"), f"{where} container")
        services = job.get("services")
        if services is None:
            continue
        if not isinstance(services, dict):
            raise DockerAccessRefused(f"{where} services has an unexpected form")
        for service_id, spec in services.items():
            service_where = f"{where} service {service_id!r}"
            if not isinstance(spec, dict):
                raise DockerAccessRefused(f"{service_where} has an unexpected form")
            _check_container(spec, service_where)


def _check_container(value: Any, where: str) -> None:
    if value is None:
        return
    if isinstance(value, str):
        if "${{" in value:
            raise DockerAccessRefused(
                f"{where} is set by an expression, which could add Docker options. "
                "Use container: {image: ...} instead"
            )
        return
    if not isinstance(value, dict):
        raise DockerAccessRefused(f"{where} has an unexpected form")
    _check_no_expression_keys(value, where)
    options = value.get("options")
    if options is not None:
        if not isinstance(options, str):
            raise DockerAccessRefused(f"{where} options has an unexpected form")
        reason = container_options_problem(options)
        if reason:
            raise DockerAccessRefused(f"{where} options: {reason}")
    volumes = value.get("volumes")
    if volumes is not None:
        if not isinstance(volumes, list):
            raise DockerAccessRefused(f"{where} volumes has an unexpected form")
        for volume in volumes:
            reason = volume_problem(volume)
            if reason:
                raise DockerAccessRefused(f"{where} volumes: {reason}")


def _check_no_expression_keys(value: Any, where: str) -> None:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if "${{" in key:
                    raise DockerAccessRefused(f"{where} uses an expression as a key")
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def container_options_problem(options: str) -> str | None:
    """Why act mustn't pass these Docker options to a job container, or None if they're fine."""
    if "${{" in options:
        return "expressions aren't allowed here, because they could add any Docker option"
    try:
        tokens = shlex.split(options)
    except ValueError:
        return "can't be read"
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if token.startswith("--"):
            name, eq, value = token.partition("=")
            if name in OPTIONS_WITHOUT_VALUE:
                if eq and value.lower() not in ("true", "false"):
                    return f"{token} isn't allowed"
                continue
            if name not in OPTIONS_WITH_VALUE:
                return f"{name} isn't allowed without Docker access"
            if not eq:
                if i >= len(tokens):
                    return f"{name} needs a value"
                value = tokens[i]
                i += 1
        elif token.startswith("-") and len(token) > 1:
            name, value = token[:2], token[2:]
            if name not in OPTIONS_WITH_VALUE:
                return f"{token} isn't allowed without Docker access"
            if value.startswith("="):
                value = value[1:]
            elif not value:
                if i >= len(tokens):
                    return f"{name} needs a value"
                value = tokens[i]
                i += 1
        else:
            return f"{token!r} isn't a Docker option"
        if name == "--tmpfs" and _covers_system_folder(value.split(":", 1)[0]):
            return f"--tmpfs over {value.split(':', 1)[0]} isn't allowed"
    return None


def _covers_system_folder(target: str) -> bool:
    norm = posixpath.normpath("/" + target.strip().lstrip("/"))
    if norm == "/":
        return True
    return any(norm == f or norm.startswith(f + "/") for f in SYSTEM_FOLDERS)


def volume_problem(volume: Any) -> str | None:
    """Why a job container mustn't have this volume, or None for named and anonymous ones."""
    if not isinstance(volume, str):
        return "a volume has an unexpected form"
    if "${{" in volume:
        return "expressions aren't allowed in volumes"
    if ":" not in volume:
        return None if volume.startswith("/") else f"{volume!r} isn't a volume Act-CI allows"
    source = volume.split(":", 1)[0]
    if NAMED_VOLUME_RE.fullmatch(source):
        return None
    return f"{source!r} is a folder of the Docker host; only named volumes are allowed"


def check_actrc(path: Path) -> None:
    """act reads ``.actrc`` in its working folder as extra command-line flags."""
    if not path.exists() and not path.is_symlink():
        return
    try:
        if path.stat().st_size > MAX_ACTRC_BYTES:
            raise DockerAccessRefused(".actrc is too large to check")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise DockerAccessRefused("Can't read .actrc") from None
    for raw in text.splitlines():
        line = raw.strip()
        if "$" in line:
            raise DockerAccessRefused(".actrc uses an environment variable")
        if not line.startswith("-"):
            continue  # act ignores lines that aren't flags
        parts = re.split(r"\s", line, maxsplit=1)
        flag, eq, value = parts[0].partition("=")
        if not eq and len(parts) > 1:
            value = parts[1]
        if flag in ACTRC_FLAGS_WITHOUT_VALUE:
            if len(parts) > 1 and not eq:
                # act would read the rest of the line as an event name or other argument.
                raise DockerAccessRefused(f".actrc gives {flag} a value it doesn't take")
            continue
        if flag in ACTRC_FLAGS_WITH_VALUE:
            if flag in ("-P", "--platform") and "self-hosted" in value:
                raise DockerAccessRefused(".actrc runs jobs on Act-CI's own computer")
            continue
        raise DockerAccessRefused(f".actrc sets {flag}, which isn't allowed without Docker access")
