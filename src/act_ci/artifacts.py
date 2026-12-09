"""Keep the files a run uploads with ``actions/upload-artifact`` (ACT-36).

act's artifact server writes uploads into the run's temporary folder, which is deleted when the
run ends. When the run ends (passed, failed, cancelled or timed out), Act-CI copies them into
``<data dir>/artifacts/<run id>/`` and lists them in the database, so people can download them
later.

act v0.2.98 stores uploads like this, below ``--artifact-server-path``:

- upload-artifact v4: ``<workflow run id>/<artifact name>/<artifact name>.zip``, one zip per
  artifact.
- upload-artifact v3: ``<workflow run id>/<artifact name>/<path in the artifact>``, one file per
  uploaded file. Files the action sent gzip-compressed end with ``.gz__``; they're unpacked while
  copying.

Copying is careful, because jobs choose the names and contents:

- Only regular files are copied. Symlinks, and anything else that isn't a plain folder or file,
  are skipped, and files are opened without following symlinks.
- Names with ``..``, control characters or other surprises are skipped. Kept files are stored
  under numbered names (``<run folder>/<n>``), so a name never becomes a path on disk.
- Sizes are counted while copying, never taken from the files. Copying stops at the per-run
  limit; to stay under the total limit, the oldest runs' artifacts are deleted first. A file that
  doesn't fit is dropped whole, and the run records that its artifacts were cut.
- If the disk fills up, copying stops and the run still finishes normally.

Kept artifacts are deleted with their run (when its repository is removed), when they expire,
and, oldest first, when newer ones need room under the total limit.
"""

from __future__ import annotations

import errno
import gzip
import itertools
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any, Iterator

from act_ci.config import Settings
from act_ci.db import Database, utc_now_iso

logger = logging.getLogger("act_ci.artifacts")

MIB = 1024 * 1024
# Stops runs that upload thousands of small files (v3 uploads every file separately).
MAX_FILES_PER_RUN = 2000
# Files and folders looked at in act's folder, kept or not: a job can create many more.
MAX_SCANNED_ENTRIES = 10 * MAX_FILES_PER_RUN
# What jobs may send to act's artifact server in one run, on top of the per-run limit: request
# headers and the small JSON calls around each upload.
UPLOAD_MARGIN_BYTES = 1024 * 1024
# While act runs, uploads stop when the disk with act's folder has less free space than this.
MIN_FREE_BYTES = 256 * 1024 * 1024
MAX_NAME_CHARS = 255
MAX_PATH_CHARS = 1024
# How deep folders inside one artifact may go.
MAX_DEPTH = 32
PIECE_BYTES = 1024 * 1024
GZIP_SUFFIX = ".gz__"  # act's marker for files uploaded with Content-Encoding: gzip

_RUN_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_STORED_NAME_RE = re.compile(r"[0-9]{1,6}")
_UNSAFE_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\\]")

# One lock per artifacts folder, shared by the worker (copying, cleaning) and the web app
# (deleting with a repository), which each make their own store.
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(root: Path) -> threading.Lock:
    key = str(root)
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes")


def artifact_server_requested() -> bool:
    """``ACT_CI_ARTIFACT_SERVER=1``: the admin asked for act's artifact server explicitly."""
    return _truthy(os.environ.get("ACT_CI_ARTIFACT_SERVER"))


def artifact_server_enabled(settings: Settings, *, untrusted: bool = False) -> bool:
    """act's artifact server runs if it's asked for, or if artifacts are kept.

    Fork pull request runs keep nothing, so they only get it when it's asked for explicitly.
    """
    if untrusted:
        return artifact_server_requested()
    return artifact_server_requested() or settings.artifacts_max_mb > 0


def upload_allowance(run_max_bytes: int) -> int:
    """Bytes jobs may send to act's artifact server in one run (ACT_CI_ARTIFACTS_RUN_MAX_MB
    plus a little for the HTTP around the uploads)."""
    return run_max_bytes + UPLOAD_MARGIN_BYTES + run_max_bytes // 20


@dataclass
class FolderUse:
    bytes: int = 0
    entries: int = 0
    too_many: bool = False  # stopped counting at ``max_entries``


def folder_use(folder: Path, *, max_entries: int = MAX_SCANNED_ENTRIES) -> FolderUse:
    """Bytes in the regular files below ``folder``, without following links. Stops counting
    after ``max_entries`` files and folders."""
    use = FolderUse()
    stack = [str(folder)]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for entry in it:
                use.entries += 1
                if use.entries > max_entries:
                    use.too_many = True
                    return use
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        use.bytes += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    return use


def safe_download_name(name: str) -> str:
    """A file name that's safe in a Content-Disposition header: ASCII letters, digits, ``._-``."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned[:120] or "artifact"


def _valid_part(part: str) -> bool:
    return (
        bool(part)
        and part not in (".", "..")
        and len(part) <= MAX_NAME_CHARS
        and "/" not in part
        and not _UNSAFE_CHARS_RE.search(part)
    )


@dataclass
class KeptFile:
    """One kept file. ``artifact`` is the artifact's name, ``path`` the file's path in it."""

    id: int
    run_id: str
    artifact: str
    path: str
    size_bytes: int
    stored_name: str
    created_at: str


@dataclass
class CollectResult:
    files: int = 0
    bytes: int = 0
    truncated: bool = False
    skipped: int = 0
    scanned: int = 0  # files and folders looked at in act's folder
    scan_stopped: bool = False
    notes: list[str] = field(default_factory=list)
    evicted_runs: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if not self.files and not self.truncated and not self.skipped:
            return ""
        noun = "file" if self.files == 1 else "files"
        lines = [f"Kept {self.files} artifact {noun} ({_mb(self.bytes)})."]
        lines.extend(self.notes)
        if self.evicted_runs:
            lines.append(
                f"Deleted the artifacts of {len(self.evicted_runs)} older run(s) to stay under "
                "the total limit."
            )
        return "\n".join(lines) + "\n"


def _mb(size: int) -> str:
    if size < MIB:
        return f"{size / 1024:.0f} KB" if size >= 1024 else f"{size} bytes"
    return f"{size / MIB:.1f} MB"


class _LimitReached(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _DiskFull(Exception):
    pass


class ArtifactStore:
    def __init__(
        self,
        root: Path,
        db: Database,
        *,
        total_max_bytes: int,
        run_max_bytes: int,
        keep_days: int,
    ) -> None:
        self.root = root
        self.db = db
        self.total_max_bytes = max(0, total_max_bytes)
        self.run_max_bytes = max(0, min(run_max_bytes, self.total_max_bytes))
        self.keep_days = max(0, keep_days)
        self._lock = _lock_for(root)

    @classmethod
    def from_settings(cls, settings: Settings, db: Database) -> "ArtifactStore":
        return cls(
            settings.artifacts_dir,
            db,
            total_max_bytes=settings.artifacts_max_mb * MIB,
            run_max_bytes=settings.artifacts_run_max_mb * MIB,
            keep_days=settings.artifacts_days,
        )

    @property
    def enabled(self) -> bool:
        """Whether new runs' artifacts are kept. Kept ones can be downloaded either way."""
        return self.total_max_bytes > 0 and self.run_max_bytes > 0

    # ---- Reading ----

    def list_files(self, run_id: str) -> list[KeptFile]:
        """The run's kept files, by artifact name and path. Use ``open_file`` to read one."""
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM run_artifacts WHERE run_id = ? ORDER BY artifact_name, path, id",
                (run_id,),
            ).fetchall()
        return [_kept(r) for r in rows]

    def files_fingerprint(self, run_id: str) -> tuple[int, int, int]:
        """(files, total bytes, last row) of a run's kept files, for cache keys."""
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS b, "
                "COALESCE(MAX(id), 0) AS last FROM run_artifacts WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return int(row["n"]), int(row["b"]), int(row["last"])

    def run_summary(self, run_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM run_artifact_sets WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        summary = dict(row)
        summary["expires_at"] = self.expires_at(summary["kept_at"])
        return summary

    def expires_at(self, kept_at: str) -> str | None:
        if self.keep_days <= 0:
            return None
        kept = _parse_iso(kept_at)
        if kept is None:
            return None
        return (kept + timedelta(days=self.keep_days)).isoformat().replace("+00:00", "Z")

    def get_file(self, run_id: str, file_id: int) -> KeptFile | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM run_artifacts WHERE run_id = ? AND id = ?", (run_id, file_id)
            ).fetchone()
        return _kept(row) if row else None

    def file_exists(self, kept: KeptFile) -> bool:
        """True if the kept file is still on disk, as a regular file."""
        return _stored_file_ok(self.root, kept.run_id, kept.stored_name)

    def open_file(self, kept: KeptFile) -> IO[bytes]:
        """Open a kept file for reading. Raises FileNotFoundError if it's gone."""
        if not _RUN_ID_RE.fullmatch(kept.run_id) or not _STORED_NAME_RE.fullmatch(
            kept.stored_name
        ):
            raise FileNotFoundError(kept.stored_name)
        path = self.root / kept.run_id / kept.stored_name
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FileNotFoundError(str(path))
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    def total_bytes(self) -> int:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(total_bytes), 0) AS b FROM run_artifact_sets"
            ).fetchone()
        return int(row["b"])

    # ---- Copying a finished run's artifacts ----

    def collect(self, run_id: str, source: Path) -> CollectResult:
        """Copy the artifacts act stored in ``source`` for this run. Never raises for problems
        with the files themselves; returns what was kept."""
        result = CollectResult()
        if not self.enabled or not _RUN_ID_RE.fullmatch(run_id):
            return result
        # One more than can be kept, so the limit below still says the run had more.
        candidates = list(itertools.islice(_find_uploads(source, result), MAX_FILES_PER_RUN + 1))
        if result.scan_stopped:
            result.truncated = True
            result.notes.append(
                f"Stopped looking after {MAX_SCANNED_ENTRIES} files and folders in the uploads."
            )
        if not candidates and not result.skipped and not result.scan_stopped:
            return result
        with self._lock:
            self._collect_locked(run_id, candidates, result)
        return result

    def _collect_locked(
        self, run_id: str, candidates: list["_Upload"], result: CollectResult
    ) -> None:
        dest_dir = self.root / run_id
        self._delete_run_locked(run_id)  # a run's artifacts are only collected once
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            result.truncated = True
            result.notes.append(f"Couldn't keep the artifacts: {exc.strerror or exc}.")
            return
        others = self.total_bytes()
        kept: list[tuple[str, str, int, str]] = []
        seen: set[tuple[str, str]] = set()
        try:
            for upload in candidates:
                if (upload.artifact, upload.path) in seen:
                    result.skipped += 1
                    continue
                if len(kept) >= MAX_FILES_PER_RUN:
                    raise _LimitReached(
                        f"Stopped at {MAX_FILES_PER_RUN} files, the most one run can keep."
                    )
                stored_name = str(len(kept))
                target = dest_dir / stored_name

                def fits_run(extra: int) -> None:
                    # extra: bytes of this file so far, plus the next piece
                    if result.bytes + extra > self.run_max_bytes:
                        raise _LimitReached(
                            f"Stopped at the limit of {_mb(self.run_max_bytes)} per run "
                            "(ACT_CI_ARTIFACTS_RUN_MAX_MB)."
                        )

                def make_room(extra: int) -> None:
                    # Only for a file that fits the run's limit: one that doesn't is dropped,
                    # so it must not delete older runs' artifacts first.
                    nonlocal others
                    fits_run(extra)
                    while others + result.bytes + extra > self.total_max_bytes:
                        evicted = self._evict_oldest_locked(exclude=run_id)
                        if evicted is None:
                            raise _LimitReached(
                                f"Stopped at the total limit of {_mb(self.total_max_bytes)} "
                                "(ACT_CI_ARTIFACTS_MAX_MB)."
                            )
                        result.evicted_runs.append(evicted)
                        others = self.total_bytes()

                try:
                    copied = _copy_upload(upload, target, fits_run, make_room, result)
                except _LimitReached:
                    target.unlink(missing_ok=True)
                    raise
                except _DiskFull:
                    target.unlink(missing_ok=True)
                    raise
                if copied is None:
                    target.unlink(missing_ok=True)
                    result.skipped += 1
                    continue
                seen.add((upload.artifact, upload.path))
                result.bytes += copied
                kept.append((upload.artifact, upload.path, copied, stored_name))
        except _LimitReached as exc:
            result.truncated = True
            result.notes.append(exc.reason)
        except _DiskFull:
            result.truncated = True
            result.notes.append("Stopped because the disk is full.")
        if result.skipped:
            result.notes.append(
                f"Skipped {result.skipped} item(s): symlinks, special files, unsafe names, "
                "duplicates or files that couldn't be read."
            )
        if not kept and not result.truncated:
            shutil.rmtree(dest_dir, ignore_errors=True)
            return
        self._save_locked(run_id, kept, result)

    def _save_locked(
        self, run_id: str, kept: list[tuple[str, str, int, str]], result: CollectResult
    ) -> None:
        now = utc_now_iso()
        note = " ".join(n for n in result.notes)[:1000]
        try:
            with self.db.connection(write=True) as conn:
                exists = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone()
                if not exists:
                    raise LookupError(run_id)
                conn.executemany(
                    """
                    INSERT INTO run_artifacts
                        (run_id, artifact_name, path, size_bytes, stored_name, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [(run_id, a, p, size, stored, now) for a, p, size, stored in kept],
                )
                conn.execute(
                    """
                    INSERT INTO run_artifact_sets
                        (run_id, total_bytes, file_count, truncated, note, kept_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, result.bytes, len(kept), int(result.truncated), note, now),
                )
        except Exception:
            # The run is gone, or the database can't be written: don't leave files behind.
            shutil.rmtree(self.root / run_id, ignore_errors=True)
            result.files = 0
            result.bytes = 0
            raise
        result.files = len(kept)

    # ---- Deleting ----

    def delete_runs(self, run_ids: list[str]) -> None:
        """Delete these runs' artifacts (files and rows).

        Doesn't wait for a run that's being copied: that copy checks that its run still
        exists before saving, and deletes its files if not.
        """
        for run_id in run_ids:
            self._delete_run_locked(run_id)

    def _delete_run_locked(self, run_id: str) -> None:
        if not _RUN_ID_RE.fullmatch(run_id):
            return
        with self.db.connection(write=True) as conn:
            conn.execute("DELETE FROM run_artifacts WHERE run_id = ?", (run_id,))
            conn.execute("DELETE FROM run_artifact_sets WHERE run_id = ?", (run_id,))
        shutil.rmtree(self.root / run_id, ignore_errors=True)

    def _evict_oldest_locked(self, *, exclude: str) -> str | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT run_id FROM run_artifact_sets WHERE run_id != ? "
                "ORDER BY kept_at ASC, run_id ASC LIMIT 1",
                (exclude,),
            ).fetchone()
        if row is None:
            return None
        self._delete_run_locked(str(row["run_id"]))
        return str(row["run_id"])

    def clean(self, now: datetime | None = None) -> dict[str, int]:
        """Delete expired artifacts, folders no run owns, and the oldest artifacts while the
        total is over the limit. Safe to call while runs are active."""
        stats = {"expired": 0, "orphans": 0, "over_limit": 0, "missing": 0}
        now = now or datetime.now(timezone.utc)
        with self._lock:
            # Rows whose files are gone (for example after restoring a backup, which never has
            # artifact files) would list downloads that can't work.
            with self.db.connection(write=True) as conn:
                stats["missing"] = prune_missing_files(conn, self.root)
            if not self.root.is_dir():
                return stats
            with self.db.connection() as conn:
                sets = [dict(r) for r in conn.execute(
                    "SELECT run_id, kept_at FROM run_artifact_sets ORDER BY kept_at ASC"
                ).fetchall()]
            if self.keep_days > 0:
                cutoff = now - timedelta(days=self.keep_days)
                for s in sets:
                    kept = _parse_iso(s["kept_at"])
                    if kept is not None and kept < cutoff:
                        self._delete_run_locked(s["run_id"])
                        stats["expired"] += 1
            with self.db.connection() as conn:
                owned = {
                    str(r["run_id"])
                    for r in conn.execute("SELECT run_id FROM run_artifact_sets").fetchall()
                }
            try:
                entries = list(os.scandir(self.root))
            except OSError:
                entries = []
            for entry in entries:
                if entry.name not in owned:
                    _remove_entry(entry)
                    stats["orphans"] += 1
            if self.enabled:
                while self.total_bytes() > self.total_max_bytes:
                    if self._evict_oldest_locked(exclude="") is None:
                        break
                    stats["over_limit"] += 1
        return stats


def _stored_file_ok(root: Path, run_id: str, stored_name: str) -> bool:
    if not _RUN_ID_RE.fullmatch(run_id) or not _STORED_NAME_RE.fullmatch(stored_name):
        return False
    try:
        return stat.S_ISREG(os.lstat(root / run_id / stored_name).st_mode)
    except OSError:
        return False


def prune_missing_files(conn: sqlite3.Connection, root: Path) -> int:
    """Delete artifact rows whose files aren't in ``root`` and fix their runs' totals.

    Backups (ACT-40) copy the database but never the artifact files, so after a restore the
    rows can point at files this data folder doesn't have. A run left with no kept files loses
    its summary row too. Returns how many file rows were deleted. The caller commits.
    """
    rows = conn.execute("SELECT id, run_id, stored_name FROM run_artifacts").fetchall()
    gone = [
        (int(r[0]), str(r[1]))
        for r in rows
        if not _stored_file_ok(root, str(r[1]), str(r[2]))
    ]
    if not gone:
        return 0
    conn.executemany("DELETE FROM run_artifacts WHERE id = ?", [(i,) for i, _ in gone])
    for run_id in sorted({run_id for _, run_id in gone}):
        left = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM run_artifacts WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if int(left[0]) == 0:
            conn.execute("DELETE FROM run_artifact_sets WHERE run_id = ?", (run_id,))
        else:
            conn.execute(
                "UPDATE run_artifact_sets SET file_count = ?, total_bytes = ? WHERE run_id = ?",
                (int(left[0]), int(left[1]), run_id),
            )
    return len(gone)


def _remove_entry(entry: os.DirEntry[str]) -> None:
    try:
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, ignore_errors=True)
        else:
            os.unlink(entry.path)
    except OSError:
        pass


def _kept(row: Any) -> KeptFile:
    return KeptFile(
        id=int(row["id"]),
        run_id=str(row["run_id"]),
        artifact=str(row["artifact_name"]),
        path=str(row["path"]),
        size_bytes=int(row["size_bytes"]),
        stored_name=str(row["stored_name"]),
        created_at=str(row["created_at"]),
    )


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---- Reading act's folder ----


@dataclass(frozen=True)
class _Upload:
    source: str  # full path of the file act wrote
    artifact: str
    path: str  # path inside the artifact, "/"-separated
    gzipped: bool


def _scan_sorted(folder: str | Path, result: CollectResult) -> list[os.DirEntry[str]]:
    """A folder's entries by name, counted against MAX_SCANNED_ENTRIES for the whole walk."""
    room = MAX_SCANNED_ENTRIES - result.scanned
    if room <= 0:
        result.scan_stopped = True
        return []
    with os.scandir(folder) as it:
        entries = list(itertools.islice(it, room + 1))
    if len(entries) > room:
        entries = entries[:room]
        result.scan_stopped = True
    result.scanned += len(entries)
    return sorted(entries, key=lambda e: e.name)


def _find_uploads(source: Path, result: CollectResult) -> Iterator[_Upload]:
    """Walk ``<source>/<workflow run id>/<artifact>/...`` without following symlinks."""
    try:
        top = _scan_sorted(source, result)
    except OSError:
        return
    for run_dir in top:
        if not run_dir.is_dir(follow_symlinks=False):
            result.skipped += 1
            continue
        try:
            artifacts = _scan_sorted(run_dir.path, result)
        except OSError:
            continue
        for art_dir in artifacts:
            if not art_dir.is_dir(follow_symlinks=False) or not _valid_part(art_dir.name):
                result.skipped += 1
                continue
            yield from _walk_artifact(art_dir.path, art_dir.name, [], result)


def _walk_artifact(
    folder: str, artifact: str, parts: list[str], result: CollectResult
) -> Iterator[_Upload]:
    if len(parts) >= MAX_DEPTH:
        result.skipped += 1
        return
    try:
        entries = _scan_sorted(folder, result)
    except OSError:
        return
    for entry in entries:
        name = entry.name
        if not _valid_part(name):
            result.skipped += 1
            continue
        if entry.is_symlink():
            result.skipped += 1
            continue
        if entry.is_dir(follow_symlinks=False):
            yield from _walk_artifact(entry.path, artifact, [*parts, name], result)
            continue
        if not entry.is_file(follow_symlinks=False):
            result.skipped += 1
            continue
        gzipped = name.endswith(GZIP_SUFFIX) and len(name) > len(GZIP_SUFFIX)
        clean_name = name[: -len(GZIP_SUFFIX)] if gzipped else name
        path = "/".join([*parts, clean_name])
        if len(path) > MAX_PATH_CHARS or not _valid_part(clean_name):
            result.skipped += 1
            continue
        yield _Upload(source=entry.path, artifact=artifact, path=path, gzipped=gzipped)


def _copy_upload(
    upload: _Upload, target: Path, fits_run: Any, make_room: Any, result: CollectResult
) -> int | None:
    """Copy one file, counting bytes as they're written. Returns the size, or None if the
    source couldn't be read. Raises _LimitReached or _DiskFull to stop.

    ``fits_run(size)`` checks the run's limit; ``make_room(size)`` checks it too, then deletes
    older runs' artifacts until ``size`` more fits the total. A plain file's size is known, so
    room is made before copying it; a gzipped (v3) file's only once it's unpacked."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)  # never hang on a FIFO that slipped in
    try:
        fd = os.open(upload.source, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return None
        src: IO[bytes] = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    if not upload.gzipped:
        try:
            make_room(info.st_size)
        except BaseException:
            src.close()
            raise
    written = 0
    with src:
        reader: IO[bytes] = gzip.GzipFile(fileobj=src, mode="rb") if upload.gzipped else src
        try:
            out = open(target, "xb")
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise _DiskFull() from exc
            return None
        with out:
            while True:
                try:
                    # GzipFile.read(n) returns at most n bytes, so a small file that unpacks to
                    # gigabytes is stopped at the limit like any other.
                    piece = reader.read(PIECE_BYTES)
                except (OSError, EOFError, zlib.error):
                    return None
                if not piece:
                    break
                fits_run(written + len(piece))
                try:
                    out.write(piece)
                    out.flush()
                except OSError as exc:
                    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                        raise _DiskFull() from exc
                    return None
                written += len(piece)
    make_room(written)
    return written


def download_response(kept: KeptFile, handle: IO[bytes]) -> Any:
    """Send a kept file as a download that browsers never show or run as a page."""
    from starlette.background import BackgroundTask
    from starlette.responses import StreamingResponse

    try:
        size = os.fstat(handle.fileno()).st_size
    except OSError:
        size = None

    def pieces() -> Iterator[bytes]:
        try:
            while piece := handle.read(PIECE_BYTES):
                yield piece
        finally:
            handle.close()

    headers = {
        "Content-Disposition": f'attachment; filename="{safe_download_name(kept.path)}"',
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, no-store",
    }
    if size is not None:
        headers["Content-Length"] = str(size)
    return StreamingResponse(
        pieces(),
        media_type="application/octet-stream",
        headers=headers,
        background=BackgroundTask(handle.close),
    )
