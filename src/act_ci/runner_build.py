"""Builds a repository's runner image from a Dockerfile in the repository (ACT-41).

If a repository turns this on and its commit has ``.act-ci/runner.Dockerfile``, Act-CI builds
that image on the run's slot Docker before ``act`` starts, and uses it instead of the
repository's default runner image.

- The build context is the ``.act-ci`` folder only. Act-CI copies it to a private folder first,
  refusing symbolic links and special files, so a build can't read files outside it.
- The image is tagged ``act-ci-runner/<repository id>:<hash>``. The hash covers every file in the
  folder (sorted paths, executable bits and contents), so an unchanged folder reuses the image
  and any change builds a new one.
- The build gets no secrets, credentials, build arguments, registry logins or host folders. Its
  ``RUN`` steps use the sidecar's default bridge network, behind the same job firewall as jobs.
- Fork pull request runs never build (ACT-3): they use the repository's default runner image.
- The build always pulls its ``FROM`` image again (``--pull``), so an image that a job with Docker
  access put under that name on the slot isn't baked in.
- Each slot keeps at most ``MAX_IMAGES_PER_REPO`` built images per repository, and a built image
  larger than ``ACT_CI_RUNNER_BUILD_MAX_MB`` is deleted and not used.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONTEXT_DIR = ".act-ci"
DOCKERFILE_NAME = "runner.Dockerfile"
DOCKERFILE_PATH = f"{CONTEXT_DIR}/{DOCKERFILE_NAME}"
IMAGE_REPOSITORY_PREFIX = "act-ci-runner"

# Per-repository setting: off, build and fall back to the default image if the build fails,
# or build and fail the run.
MODE_OFF = "off"
MODE_FALLBACK = "fallback"
MODE_FAIL = "fail"
MODES = (MODE_OFF, MODE_FALLBACK, MODE_FAIL)

MAX_CONTEXT_BYTES = 64 * 1024 * 1024
MAX_CONTEXT_FILES = 1000
BUILD_TIMEOUT_SECONDS = 30 * 60
# Most build output kept in the run log. Docker's output after that is dropped.
MAX_LOG_CHARS = 512 * 1024
_MASK_OVERLAP_CHARS = 16 * 1024  # longer than any secret (an SSH key is about 3 KB)
# Most built images remembered per slot.
MAX_RECORDED_IMAGES = 200
# Built images kept per repository on each slot: the one just built and the one before it.
# Older ones are deleted after each build, so a few pushes can't fill the slot's disk.
MAX_IMAGES_PER_REPO = 2

_HASH_VERSION = b"act-ci-runner-build-v1\0"
_COPY_CHUNK = 1024 * 1024


class RunnerBuildError(Exception):
    """The image can't be built from this commit. The message is shown in the run log."""

    def __init__(self, message: str) -> None:
        # File names that aren't UTF-8 decode to lone surrogates, which the database refuses.
        super().__init__(message.encode("utf-8", "backslashreplace").decode("utf-8"))


def _shown(path: bytes | str) -> str:
    """A file name for the run log, also when it isn't UTF-8 (Git allows any bytes)."""
    raw = os.fsencode(path)
    return raw.decode("utf-8", "backslashreplace")


@dataclass(frozen=True)
class BuildContext:
    folder: Path  # a private copy of the repository's .act-ci folder
    digest: str  # sha256 hex of the folder's files
    file_count: int
    total_bytes: int

    @property
    def dockerfile(self) -> Path:
        return self.folder / DOCKERFILE_NAME


def clean_mode(value: object) -> str:
    """The setting's value, or ValueError."""
    mode = str(value or MODE_OFF).strip().lower()
    if mode not in MODES:
        raise ValueError(f"Runner image build must be one of: {', '.join(MODES)}")
    return mode


def builds_runner_image(repo_row: dict[str, object]) -> bool:
    """True if the repository builds its runner image from its files (fallback or fail)."""
    return str(repo_row.get("runner_build") or MODE_OFF) in (MODE_FALLBACK, MODE_FAIL)


def dockerfile_present(workspace_dir: Path) -> bool:
    """True if the checkout has something at ``.act-ci/runner.Dockerfile``, even a bad link."""
    return os.path.lexists(workspace_dir / CONTEXT_DIR / DOCKERFILE_NAME)


def image_tag(repo_id: int, digest: str) -> str:
    return f"{IMAGE_REPOSITORY_PREFIX}/{int(repo_id)}:{digest[:32]}"


def _len_prefixed(data: bytes) -> bytes:
    return len(data).to_bytes(8, "big") + data


def prepare_context(
    workspace_dir: Path,
    dest: Path,
    *,
    max_bytes: int = MAX_CONTEXT_BYTES,
    max_files: int = MAX_CONTEXT_FILES,
) -> BuildContext:
    """Copy ``.act-ci`` from the checkout to ``dest`` and hash it.

    Raises RunnerBuildError for a symbolic link, a special file, a missing Dockerfile, or a
    folder over the limits. Never follows links, so it can't read outside the checkout.
    """
    source = workspace_dir / CONTEXT_DIR
    try:
        top = os.lstat(source)
    except FileNotFoundError:
        raise RunnerBuildError(f"There's no {CONTEXT_DIR} folder") from None
    if not stat.S_ISDIR(top.st_mode):
        raise RunnerBuildError(f"{CONTEXT_DIR} must be a folder, not a link or a file")
    dest.mkdir(parents=True)  # in the run's private temporary folder
    dest.chmod(0o755)
    hasher = hashlib.sha256(_HASH_VERSION)
    entries: list[tuple[bytes, str, Path]] = []  # (relative path, kind, source path)
    _list_folder(source, b"", entries, max_files)
    total = 0
    files = 0
    for rel, kind, path in sorted(entries):
        target = dest / os.fsdecode(rel)
        if kind == "d":
            target.mkdir()
            target.chmod(0o755)  # the image gets the modes of the copied files
            hasher.update(b"d" + _len_prefixed(rel))
            continue
        files += 1
        content_hasher = hashlib.sha256()
        size, executable = _copy_file(path, target, content_hasher, total, max_bytes)
        total += size
        hasher.update(
            b"f"
            + _len_prefixed(rel)
            + (b"x" if executable else b"-")
            + size.to_bytes(8, "big")
            + content_hasher.digest()
        )
    dockerfile = dest / DOCKERFILE_NAME
    if not dockerfile.is_file():
        raise RunnerBuildError(f"{DOCKERFILE_PATH} must be a file")
    return BuildContext(dest, hasher.hexdigest(), files, total)


def _list_folder(
    folder: Path, rel: bytes, entries: list[tuple[bytes, str, Path]], max_files: int
) -> None:
    with os.scandir(folder) as it:
        children = sorted(it, key=lambda e: os.fsencode(e.name))
    for child in children:
        child_rel = (rel + b"/" if rel else b"") + os.fsencode(child.name)
        shown = _shown(child_rel)
        if child.is_symlink():
            raise RunnerBuildError(
                f"{CONTEXT_DIR}/{shown} is a symbolic link; the build folder can't have links"
            )
        if len(entries) >= max_files:
            raise RunnerBuildError(
                f"{CONTEXT_DIR} has more than {max_files} files and folders"
            )
        if child.is_dir(follow_symlinks=False):
            entries.append((child_rel, "d", Path(child.path)))
            _list_folder(Path(child.path), child_rel, entries, max_files)
        elif child.is_file(follow_symlinks=False):
            entries.append((child_rel, "f", Path(child.path)))
        else:
            raise RunnerBuildError(f"{CONTEXT_DIR}/{shown} isn't a regular file or folder")


def _copy_file(
    source: Path, target: Path, hasher: Any, copied: int, max_bytes: int
) -> tuple[int, bool]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(source, flags)
    except OSError as exc:
        raise RunnerBuildError(f"Couldn't read {_shown(source.name)}: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RunnerBuildError(f"{_shown(source.name)} isn't a regular file")
        executable = bool(info.st_mode & 0o111)
        size = 0
        out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            # As Git checks files out: the image gets these modes. dest's parent is private.
            os.fchmod(out, 0o755 if executable else 0o644)
            while chunk := os.read(fd, _COPY_CHUNK):
                size += len(chunk)
                if copied + size > max_bytes:
                    raise RunnerBuildError(
                        f"{CONTEXT_DIR} is bigger than {max_bytes / (1024 * 1024):g} MB"
                    )
                hasher.update(chunk)
                os.write(out, chunk)
        finally:
            os.close(out)
        return size, executable
    finally:
        os.close(fd)


def build_command(
    docker: str,
    docker_host: str,
    *,
    tag: str,
    context: BuildContext,
    ram_mb: int | None = None,
    cpus: float | None = None,
) -> list[str]:
    """``docker build`` with Docker's classic builder, on the default bridge network.

    No ``--build-arg``, ``--secret``, ``--ssh``, extra hosts or other networks. With limits,
    every ``RUN`` step gets the run's RAM (without swap) and CPUs.
    """
    cmd = [
        docker, "-H", docker_host, "build",
        "--file", str(context.dockerfile),
        "--tag", tag,
        "--network", "bridge",
        "--pull",  # never bake in a local image that someone re-tagged under the FROM name
        "--force-rm",
        "--label", f"act-ci.runner-build={tag}",
    ]
    if ram_mb:
        cmd += ["--memory", f"{int(ram_mb)}m", "--memory-swap", f"{int(ram_mb)}m"]
    if cpus:
        cmd += ["--cpu-period", "100000", "--cpu-quota", str(max(1000, round(cpus * 100000)))]
    cmd.append(str(context.folder))
    return cmd


def build_env(home: Path) -> dict[str, str]:
    """A bare environment: an empty Docker config, so no registry logins are sent."""
    docker_config = home / ".docker"
    docker_config.mkdir(parents=True, exist_ok=True, mode=0o700)
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "DOCKER_CONFIG": str(docker_config),
        # The Act-CI image has no buildx, so say which builder to use rather than rely on it.
        "DOCKER_BUILDKIT": "0",
        "LC_ALL": "C.UTF-8",
    }


def load_recorded_images(path: Path) -> dict[str, dict[str, object]]:
    """The images Act-CI built on a slot: tag -> {"id", "at"}. Empty if it can't be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(tag): entry
        for tag, entry in data.items()
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }


def record_image(path: Path, tag: str, image_id: str, *, now: float) -> None:
    """Remember that Act-CI built this image under this tag on the slot."""
    with _RECORDS_LOCK:
        records = load_recorded_images(path)
        records[tag] = {"id": image_id, "at": now}
        newest = sorted(
            records.items(), key=lambda kv: float(kv[1].get("at") or 0), reverse=True
        )
        kept = dict(newest[:MAX_RECORDED_IMAGES])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp")
        tmp.write_text(json.dumps(kept, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)


_RECORDS_LOCK = threading.Lock()


def forget_repo_images(path: Path, repo_id: int) -> int:
    """Forget the images built for a removed repository on one slot. Returns how many.

    The images themselves go with the slot's normal image clean-up once they're unused.
    """
    prefix = f"{IMAGE_REPOSITORY_PREFIX}/{int(repo_id)}:"
    with _RECORDS_LOCK:
        records = load_recorded_images(path)
        kept = {tag: entry for tag, entry in records.items() if not tag.startswith(prefix)}
        removed = len(records) - len(kept)
        if removed:
            tmp = path.with_name(f"{path.name}.tmp")
            tmp.write_text(json.dumps(kept, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
    return removed


def forget_images(path: Path, tags: set[str]) -> int:
    """Forget images Act-CI deleted from a slot. Returns how many were recorded."""
    with _RECORDS_LOCK:
        records = load_recorded_images(path)
        kept = {tag: entry for tag, entry in records.items() if tag not in tags}
        removed = len(records) - len(kept)
        if removed:
            tmp = path.with_name(f"{path.name}.tmp")
            tmp.write_text(json.dumps(kept, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
    return removed


def old_repo_images(
    tags: set[str], records: dict[str, dict[str, object]], repo_id: int, keep_tag: str
) -> list[str]:
    """The repository's built image tags to delete so at most MAX_IMAGES_PER_REPO stay,
    counting ``keep_tag``. Newest builds are kept; tags Act-CI has no record of go first."""
    prefix = f"{IMAGE_REPOSITORY_PREFIX}/{int(repo_id)}:"
    others = {t for t in tags if t.startswith(prefix) and t != keep_tag}
    ordered = sorted(
        others, key=lambda t: (float((records.get(t) or {}).get("at") or 0), t), reverse=True
    )
    return ordered[max(0, MAX_IMAGES_PER_REPO - 1) :]


def recorded_image_id(path: Path, tag: str) -> str | None:
    entry = load_recorded_images(path).get(tag)
    return str(entry["id"]) if entry else None


class BuildLog:
    """Collects build output and adds it to the run log a few lines at a time, masked."""

    def __init__(self, append: Callable[[str], None], mask: Callable[[str], str]) -> None:
        self._append = append
        self._mask = mask
        self._pending = ""
        self._kept = 0
        self._truncated = False

    def feed(self, text: str) -> None:
        if self._truncated:
            return
        self._pending += text
        if len(self._pending) >= 16 * 1024:
            self.flush(whole_lines=True)

    def flush(self, *, whole_lines: bool = False) -> None:
        text = self._pending
        if whole_lines:
            cut = text.rfind("\n") + 1
            if cut == 0:
                if len(text) < 64 * 1024:
                    return
                # A very long line: don't hold on to it, but mask it first and keep its end
                # back, so a secret that goes on in the next output is masked whole.
                text = self._mask(text)
                cut = max(0, len(text) - _MASK_OVERLAP_CHARS)
            text, self._pending = text[:cut], text[cut:]
        else:
            self._pending = ""
        if not text or self._truncated:
            return
        # Masked before it's cut, so a secret across the cut is masked whole.
        text = self._mask(text)
        room = MAX_LOG_CHARS - self._kept
        if len(text) > room:
            text = text[:room] + "\n[Build output cut short: it's longer than the log keeps]\n"
            self._truncated = True
            self._pending = ""
        self._kept += len(text)
        self._append(text)
