"""Stores ``actions/cache`` data, and decides who can use it.

A repository's saved entries never change. Each run uploads to its own folder, and later jobs in
that run can use those entries. They're added to the repository's saved entries only if the run
can save and finishes normally. Otherwise they're deleted. Adding entries, instead of replacing
the whole cache, means runs that save at the same time don't overwrite each other.

As on GitHub, each saved entry belongs to a scope: the default branch, or one other branch. A
run saves to its own branch's scope, and reads it before the default branch's. Only the default
branch's latest commit can save to the default branch's scope, so other branches can't change
what it uses.

All repositories share one size limit. A repository that saves a lot can push out other
repositories' entries that haven't been used for longer.

Limits are checked before anything is written.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("act_ci.dep_cache")

MIB = 1024 * 1024
# Never write cache data that would leave less free space than this. The database needs it.
MIN_FREE_BYTES = 1024 * MIB
# The same as GitHub: entries go after 7 days without use. There's also a maximum age.
MAX_UNUSED_SECONDS = 7 * 24 * 3600
MAX_AGE_SECONDS = 30 * 24 * 3600
MAX_ENTRIES_PER_RUN = 200
MAX_ENTRIES = 5000
MAX_RANGES_PER_ENTRY = 2000  # actions upload 32 MiB at a time by default
# Even a tiny file uses some disk space.
MIN_ENTRY_BYTES = 4096
MAX_KEY_CHARS = 512
MAX_SCOPE_CHARS = 1024
# The index is only a cache: if its layout changes, it is deleted and started again.
INDEX_VERSION = 2

_SHA_RE = re.compile(r"[0-9a-f]{40,64}")


DEFAULT_SCOPE = "default"
BRANCH_PREFIX = "refs/heads/"


@dataclass(frozen=True)
class CacheAccess:
    """Which entries a run can read, in lookup order, and where it can save.

    Like GitHub, a branch run reads its own branch's entries first, then the default branch's.
    Scopes are ``default`` or a full branch ref such as ``refs/heads/feature``.
    """

    read_scopes: tuple[str, ...] = ()
    save_scope: str | None = None

    @property
    def usable(self) -> bool:
        return bool(self.read_scopes)


NO_ACCESS = CacheAccess()


def cache_access(
    remote_refs: str, commit_sha: str, *, changed: bool, requested_ref: str | None = None
) -> CacheAccess:
    """Decide what a run may do from the Git server's own list of refs.

    ``remote_refs`` is the output of ``git ls-remote origin HEAD refs/heads/* refs/tags/*``, so it
    leaves out pull request refs such as ``refs/pull/1/head``, which can come from forks. What the
    caller asked for, such as the ref or event, never gives more access: ``requested_ref`` only
    picks between branches that the Git server says point at this commit. ``changed`` means the
    run uses an overlay or replacement workflow, so its code isn't exactly that commit, and it
    can't save.

    - The default branch's latest commit reads and saves the default branch's entries.
    - Another branch's latest commit reads its branch's entries, then the default branch's, and
      saves to its branch's.
    - A tagged commit only reads the default branch's entries.
    - Anything else, such as a commit only in a pull request from a fork, gets no cache.
    """
    if not _SHA_RE.fullmatch(commit_sha):
        return NO_ACCESS
    refs: dict[str, str] = {}
    for line in remote_refs.splitlines():
        sha, tab, name = line.partition("\t")
        if tab and _SHA_RE.fullmatch(sha):
            refs[name.strip()] = sha
    if refs.get("HEAD") == commit_sha:
        return CacheAccess((DEFAULT_SCOPE,), None if changed else DEFAULT_SCOPE)
    branches = sorted(
        name
        for name, sha in refs.items()
        if sha == commit_sha and name.startswith(BRANCH_PREFIX) and len(name) <= MAX_SCOPE_CHARS
    )
    if branches:
        wanted = (requested_ref or "").strip()
        wanted = wanted if wanted.startswith(BRANCH_PREFIX) else BRANCH_PREFIX + wanted
        branch = wanted if wanted in branches else branches[0]
        return CacheAccess((branch, DEFAULT_SCOPE), None if changed else branch)
    tagged = any(
        sha == commit_sha for name, sha in refs.items() if name.startswith("refs/tags/")
    )
    return CacheAccess((DEFAULT_SCOPE,), None) if tagged else NO_ACCESS


class CacheError(Exception):
    """A request the cache turns down. Actions show a warning, and the job continues."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class _Upload:
    id: int
    key: str
    version: str
    path: Path
    created_at: float
    charged: int = MIN_ENTRY_BYTES  # counted towards the run's limit, up to the highest byte
    ranges: list[tuple[int, int]] = field(default_factory=list)  # fully written: [start, end)
    writing: list[tuple[int, int]] = field(default_factory=list)
    complete: bool = False


@dataclass(frozen=True)
class Hit:
    key: str
    entry: str  # the ID to use with open_entry()


class RunCache:
    """One run's view of its repository's cache. Safe to use from several threads."""

    def __init__(
        self,
        cache: DependencyCache,
        *,
        run_id: str,
        key: str,
        access: CacheAccess,
        generation: int,
    ) -> None:
        if not access.usable:
            raise ValueError("A run without cache access can't open the cache")
        self.run_id = run_id
        self.repo_key = key
        self.access = access
        self.token = secrets.token_hex(32)
        self.folder = cache.run_folder(run_id)
        self._cache = cache
        self._generation = generation
        self._lock = threading.Lock()
        self._uploads: dict[int, _Upload] = {}
        self._next_id = 1
        self._used = 0
        self._closed = False

    @property
    def can_save(self) -> bool:
        return self.access.save_scope is not None

    @property
    def own_scope(self) -> str:
        """Where this run's entries would go. Its own entries are found first."""
        return self.access.save_scope or self.access.read_scopes[0]

    def find(self, keys: list[str], version: str) -> Hit | None:
        """Look in each scope in order, as GitHub does: the run's branch, then the default one.

        In each scope, try each key in order: first an exact match, then the newest entry that
        starts with it. Like GitHub, this ignores upper and lower case in keys.
        """
        with self._lock:
            self._check_open()
            own = [
                (u.created_at, u.key, f"run-{u.id}")
                for u in self._uploads.values()
                if u.complete and u.version == version
            ]
        for index, scope in enumerate(self.access.read_scopes):
            candidates = self._cache.saved_entries(self.repo_key, scope, version)
            if index == 0:
                candidates += own
            candidates.sort(key=lambda item: item[0], reverse=True)
            for wanted in (key.lower() for key in keys if key):
                for matches in (str.__eq__, str.startswith):
                    for _, key, entry in candidates:
                        if matches(key.lower(), wanted):
                            return Hit(key, entry)
        return None

    def open_entry(self, entry: str) -> int | None:
        """Open a finished entry that this run may read. Returns a file descriptor."""
        match = re.fullmatch(r"run-(\d{1,9})", entry)
        if match is None:
            return self._cache.open_saved(self.repo_key, self.access.read_scopes, entry)
        with self._lock:
            self._check_open()
            upload = self._uploads.get(int(match.group(1)))
            if upload is None or not upload.complete:
                return None
            return os.open(upload.path, os.O_RDONLY | os.O_CLOEXEC)

    def reserve(self, key: str, version: str, size: int | None) -> int:
        if not (0 < len(key) <= MAX_KEY_CHARS and 0 < len(version) <= MAX_KEY_CHARS):
            raise CacheError(400, "The cache key or version is missing or too long")
        if "," in key:
            raise CacheError(400, "Cache keys can't contain commas")
        saved = self._cache.saved_entries(self.repo_key, self.own_scope, version)
        with self._lock:
            self._check_open()
            same = (u.key for u in self._uploads.values() if u.version == version)
            if key.lower() in {k.lower() for k in same} | {k.lower() for _, k, _ in saved}:
                raise CacheError(409, "This cache key already exists")
            if len(self._uploads) >= MAX_ENTRIES_PER_RUN:
                raise CacheError(400, "This run has saved too many cache entries")
            if size is not None and size > self._cache.max_bytes - self._used:
                raise CacheError(400, "This cache is over the size limit")
            if MIN_ENTRY_BYTES > self._cache.max_bytes - self._used:
                raise CacheError(400, "This run is over the cache size limit")
            self._cache.reserve_disk(MIN_ENTRY_BYTES)
            upload_id = self._next_id
            path = self.folder / f"{upload_id}.part"
            try:
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600))
            finally:
                self._cache.release(MIN_ENTRY_BYTES)
            self._used += MIN_ENTRY_BYTES
            self._next_id += 1
            self._uploads[upload_id] = _Upload(upload_id, key, version, path, time.time())
            return upload_id

    def start_write(self, upload_id: int, start: int, end: int) -> RangeWriter:
        """Reserve space for bytes ``start`` up to, but not including, ``end``."""
        if not 0 <= start < end:
            raise CacheError(400, "Invalid Content-Range")
        with self._lock:
            upload = self._upload(upload_id)
            retry = any(start < e and s < end for s, e in upload.ranges + upload.writing)
            if retry:
                # A retry can only replace the same range, once the first attempt has finished.
                if (start, end) not in upload.ranges or any(
                    start < e and s < end for s, e in upload.writing
                ):
                    raise CacheError(400, "This range overlaps another one")
            elif len(upload.ranges) + len(upload.writing) >= MAX_RANGES_PER_ENTRY:
                raise CacheError(400, "This upload has too many parts")
            # The run's limit counts the highest byte once. Disk space is checked for the whole
            # range every time, because an earlier attempt may have reserved it without writing.
            growth = max(0, end - upload.charged)
            if growth > self._cache.max_bytes - self._used:
                raise CacheError(400, "This run is over the cache size limit")
            self._cache.reserve_disk(end - start)
            try:
                fd = os.open(upload.path, os.O_WRONLY | os.O_CLOEXEC)
            except OSError:
                self._cache.release(end - start)
                raise
            # Only now can the retry start, so a refused retry keeps the part already uploaded.
            if retry:
                upload.ranges.remove((start, end))
            self._used += growth
            upload.charged += growth
            upload.writing.append((start, end))
        return RangeWriter(self, upload, fd, start, end)

    def _finish_write(self, writer: RangeWriter) -> None:
        with self._lock:
            writer.upload.writing.remove((writer.start, writer.end))
            if writer.position == writer.end:
                writer.upload.ranges.append((writer.start, writer.end))
        self._cache.release(writer.end - writer.start)

    def commit(self, upload_id: int, size: int) -> None:
        with self._lock:
            upload = self._upload(upload_id)
            if upload.writing:
                raise CacheError(400, "Part of this cache is still uploading")
            position = 0
            for start, end in sorted(upload.ranges):
                if start != position:
                    raise CacheError(400, "Part of this cache is missing")
                position = end
            if position != size or size <= 0:
                raise CacheError(400, "The cache size doesn't match what was uploaded")
            os.truncate(upload.path, size)  # a failed part may have left bytes after the end
            os.chmod(upload.path, 0o400)
            upload.complete = True

    def close(self) -> list[_Upload]:
        """Stop all use of this run's cache. Returns its finished entries."""
        with self._lock:
            self._closed = True
            return [u for u in self._uploads.values() if u.complete and not u.writing]

    @property
    def generation(self) -> int:
        return self._generation

    def _check_open(self) -> None:
        if self._closed:
            raise CacheError(404, "This run has finished")

    def _upload(self, upload_id: int) -> _Upload:
        self._check_open()
        upload = self._uploads.get(upload_id)
        if upload is None:
            raise CacheError(404, "This cache entry wasn't reserved")
        if upload.complete:
            raise CacheError(400, "This cache entry is already complete")
        return upload


class RangeWriter:
    """Writes one range. It can't write past the end, even if the client sends too much."""

    def __init__(self, run: RunCache, upload: _Upload, fd: int, start: int, end: int) -> None:
        self.upload, self.start, self.end = upload, start, end
        self.position = start
        self._run, self._fd = run, fd

    def write(self, data: bytes) -> None:
        if len(data) > self.end - self.position:
            raise CacheError(400, "More data was sent than the Content-Range allows")
        view = memoryview(data)
        while view:
            written = os.pwrite(self._fd, view, self.position)
            self.position += written
            view = view[written:]

    def __enter__(self) -> RangeWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            os.close(self._fd)
        finally:
            self._run._finish_write(self)


class DependencyCache:
    """All methods do file or database work, so call them from a worker thread."""

    def __init__(self, root: Path, max_bytes: int) -> None:
        self.root = root
        self.max_bytes = max_bytes
        self._lock = threading.RLock()
        self._generation = 0
        self._pending = 0  # reserved, but maybe not on disk yet
        self._ready = False

    @property
    def enabled(self) -> bool:
        return self.max_bytes > 0

    @property
    def _blobs(self) -> Path:
        return self.root / "entries"

    @property
    def _index(self) -> Path:
        return self.root / "index.db"

    def run_folder(self, run_id: str) -> Path:
        return self.root / "runs" / run_id

    @staticmethod
    def repo_key(repo_id: int, git_url: str) -> str:
        """A different Git URL gets a different cache. Repository IDs are never reused."""
        return hashlib.sha256(f"{repo_id}\0{git_url}".encode()).hexdigest()

    # ---- Starting up and cleaning ----

    def start(self, repo_keys: set[str]) -> None:
        """Remove anything left by interrupted runs, deleted repositories or crashes.

        If the cache is damaged, it's deleted. If its folder can't be used, the cache is turned
        off. Either way, Act-CI still starts.
        """
        with self._lock:
            if not self.enabled:
                shutil.rmtree(self.root, ignore_errors=True)
                return
            for attempt in (1, 2):
                try:
                    self._open_index()
                    self.clean(repo_keys)
                    return
                except (OSError, sqlite3.Error) as exc:
                    self._ready = False
                    logger.warning("The dependency cache can't be opened: %s", exc)
                    if attempt == 1:
                        shutil.rmtree(self.root, ignore_errors=True)
            logger.error("The dependency cache is off because its folder can't be used")
            self.max_bytes = 0

    def _open_index(self) -> None:
        shutil.rmtree(self.root / "runs", ignore_errors=True)
        for folder in (self.root, self.root / "runs", self._blobs):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(self._connect()) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
        if tables and version != INDEX_VERSION:
            # An older layout. The cache can always be filled again, so start a new one.
            logger.info("Starting a new dependency cache, because its layout changed")
            shutil.rmtree(self.root)
            for folder in (self.root, self.root / "runs", self._blobs):
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS entries (id TEXT PRIMARY KEY, repo TEXT NOT NULL, "
                "scope TEXT NOT NULL, key TEXT NOT NULL, version TEXT NOT NULL, "
                "size INTEGER NOT NULL, created_at REAL NOT NULL, used_at REAL NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS by_scope ON entries (repo, scope, version)"
            )
            conn.execute(f"PRAGMA user_version = {INDEX_VERSION}")
            rows = dict(conn.execute("SELECT id, size FROM entries").fetchall())
            # Files and rows that don't match were left by a crash.
            on_disk: dict[str, int] = {}
            for path in self._blobs.iterdir():
                size = path.stat().st_size
                if rows.get(path.name) == size:
                    on_disk[path.name] = size
                else:
                    path.unlink()
            missing = [(entry,) for entry in rows if entry not in on_disk]
            conn.executemany("DELETE FROM entries WHERE id = ?", missing)
        self._ready = True

    def clean(self, repo_keys: set[str]) -> None:
        """Delete expired entries, deleted repositories' entries, and anything over the limit."""
        with self._lock:
            if not self._ready:
                return
            now = time.time()
            with closing(self._connect()) as conn:
                rows = conn.execute("SELECT id, repo, created_at, used_at FROM entries").fetchall()
            self._delete(
                entry
                for entry, repo, created_at, used_at in rows
                if repo not in repo_keys
                or now - created_at > MAX_AGE_SECONDS
                or now - used_at > MAX_UNUSED_SECONDS
            )
            self._apply_limit()

    def clear(self) -> int:
        """Delete every saved entry and return its size. Active runs can't save theirs."""
        with self._lock:
            self._generation += 1
            size = self.saved_bytes()
            if self._ready:
                with closing(self._connect()) as conn:
                    rows = conn.execute("SELECT id FROM entries").fetchall()
                self._delete(entry for (entry,) in rows)
            return size

    def saved_bytes(self) -> int:
        with self._lock:
            if not self._ready:
                return 0
            try:
                with closing(self._connect()) as conn:
                    return int(conn.execute(f"SELECT {_TOTAL_SQL} FROM entries").fetchone()[0])
            except sqlite3.Error as exc:
                logger.warning("Could not read the dependency cache: %s", exc)
                return 0

    # ---- Runs ----

    def open_run(
        self, *, repo_id: int, git_url: str, run_id: str, access: CacheAccess
    ) -> RunCache | None:
        with self._lock:
            if not self.enabled or not self._ready or not access.usable:
                return None
            run = RunCache(
                self,
                run_id=run_id,
                key=self.repo_key(repo_id, git_url),
                access=access,
                generation=self._generation,
            )
            try:
                shutil.rmtree(run.folder, ignore_errors=True)
                run.folder.mkdir(parents=True, mode=0o700)
            except OSError as exc:
                logger.warning("Run %s will not use the dependency cache: %s", run_id, exc)
                return None
            return run

    def close_run(self, run: RunCache, *, save: bool) -> None:
        """Add the run's finished entries to the saved cache if allowed, then delete the rest."""
        uploads = run.close()
        scope = run.access.save_scope
        try:
            if save and scope is not None:
                for upload in uploads:
                    _sync(upload.path)  # slow, so do it before taking the lock
                with self._lock:
                    if self._ready and run.generation == self._generation:
                        for upload in uploads:
                            try:
                                self._add(run.repo_key, scope, upload)
                            except (OSError, sqlite3.Error) as exc:
                                logger.warning(
                                    "Could not save a cache entry from %s: %s", run.run_id, exc
                                )
                        self._apply_limit()
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Could not save the cache from %s: %s", run.run_id, exc)
        finally:
            shutil.rmtree(run.folder, ignore_errors=True)

    def _add(self, repo: str, scope: str, upload: _Upload) -> None:
        # Another run may have saved this key first. Entries never change, so keep that one.
        if any(
            key.lower() == upload.key.lower()
            for _, key, _ in self.saved_entries(repo, scope, upload.version)
        ):
            return
        entry = secrets.token_hex(16)
        # Move the file first. If we crash before adding the row, start() deletes the file.
        size = upload.path.stat().st_size
        blob = self._blobs / entry
        os.replace(upload.path, blob)
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO entries (id, repo, scope, key, version, size, created_at, "
                    "used_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        entry, repo, scope, upload.key, upload.version, size,
                        upload.created_at, time.time(),
                    ),
                )
        except BaseException:
            blob.unlink(missing_ok=True)  # don't leave a file that nothing tracks
            raise

    # ---- Saved entries ----

    def saved_entries(self, repo: str, scope: str, version: str) -> list[tuple[float, str, str]]:
        """Return each entry's creation time, key and ID."""
        with self._lock:
            if not self._ready:
                return []
            now = time.time()
            try:
                with closing(self._connect()) as conn:
                    return conn.execute(
                        "SELECT created_at, key, id FROM entries WHERE repo = ? AND scope = ? "
                        "AND version = ? AND created_at >= ? AND used_at >= ?",
                        (repo, scope, version, now - MAX_AGE_SECONDS, now - MAX_UNUSED_SECONDS),
                    ).fetchall()
            except sqlite3.Error as exc:
                logger.warning("Could not read the dependency cache: %s", exc)
                return []

    def open_saved(self, repo: str, scopes: tuple[str, ...], entry: str) -> int | None:
        """Open a saved entry, only if it's in one of these scopes of this repository."""
        with self._lock:
            if not self._ready or not scopes:
                return None
            try:
                with closing(self._connect()) as conn, conn:
                    marks = ", ".join("?" * len(scopes))
                    changed = conn.execute(
                        f"UPDATE entries SET used_at = ? WHERE id = ? AND repo = ? "
                        f"AND scope IN ({marks})",
                        (time.time(), entry, repo, *scopes),
                    ).rowcount
                if changed != 1:
                    return None
                # An open file can still be read if its entry is deleted.
                return os.open(self._blobs / entry, os.O_RDONLY | os.O_CLOEXEC)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Could not open a cache entry: %s", exc)
                return None

    def _apply_limit(self) -> None:
        """Delete the entries that haven't been used for longest until everything fits."""
        with closing(self._connect()) as conn:
            rows: list[tuple[str, int]] = conn.execute(
                f"SELECT id, {_SIZE_SQL} FROM entries ORDER BY used_at, created_at"
            ).fetchall()
        total, count, remove = sum(size for _, size in rows), len(rows), []
        for entry, size in rows:
            if total <= self.max_bytes and count <= MAX_ENTRIES:
                break
            remove.append(entry)
            total, count = total - size, count - 1
        self._delete(remove)

    def _delete(self, entries: Any) -> None:
        # Delete the rows first. If we crash before deleting the files, start() deletes them.
        ids = list(entries)
        if ids:
            with closing(self._connect()) as conn, conn:
                conn.executemany("DELETE FROM entries WHERE id = ?", [(i,) for i in ids])
            for entry in ids:
                (self._blobs / entry).unlink(missing_ok=True)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._index, timeout=5)

    # ---- Disk space ----

    def reserve_disk(self, size: int) -> None:
        """Count space before it's written, so parallel uploads can't all use the same space."""
        with self._lock:
            if shutil.disk_usage(self.root).free - self._pending - size < MIN_FREE_BYTES:
                raise CacheError(400, "The server doesn't have enough free disk space")
            self._pending += size

    def release(self, size: int) -> None:
        with self._lock:
            self._pending -= size


_SIZE_SQL = f"MAX(size, {MIN_ENTRY_BYTES})"
_TOTAL_SQL = f"COALESCE(SUM({_SIZE_SQL}), 0)"


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
