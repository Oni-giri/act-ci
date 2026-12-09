"""Backups of the Act-CI database, and restoring them (ACT-40).

A backup is a .tar.gz file with two entries: ``manifest.json`` (Act-CI version, schema version,
time, a checksum of the database and a one-way ID of the master key) and ``act_ci.db``, a
consistent copy of the database made with ``VACUUM INTO`` (safe while runs are writing).

The manifest is signed with an HMAC keyed by a key derived from the master key, and it holds the
database's SHA-256, so a restore can tell that nobody changed the backup after it was made.
Changing a backup (for example a repository's Git URL, so its next run sends the secrets
elsewhere) needs the master key. A backup that isn't signed, or whose signature doesn't match, is
refused before anything changes.

The master key is never in a backup, so a stolen backup can't be used to read secrets. It must be
backed up separately. Run artifacts, the dependency cache, workspaces and Docker images aren't in
it either.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import io
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import IO, Any, Callable, Iterator

from cryptography.fernet import InvalidToken

from act_ci import __version__
from act_ci.security import SecretBox

FORMAT = "act-ci-backup"
FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
DB_NAME = "act_ci.db"
MAX_MANIFEST_BYTES = 64 * 1024
# tar keeps long names and extended headers in entries of their own, which tarfile reads into
# memory whole. Ours are tiny; a large one is a file made to use up memory.
MAX_TAR_HEADER_BYTES = 64 * 1024
MAX_TAR_HEADERS = 8  # long-name and pax header entries in one archive (a backup has two files)
MAC_FIELD = "manifest_hmac_sha256"
CHUNK_BYTES = 1024 * 1024
# Keep this much disk free on top of what a backup or restore needs.
FREE_SPACE_MARGIN_BYTES = 64 * 1024 * 1024
BACKUP_TEMP_PREFIX = ".backup-tmp-"
RESTORE_TEMP_PREFIX = ".restore-tmp-"
LOCK_FILE_NAME = ".act-ci.lock"
# Temp folders older than this are left over from a backup that was killed.
STALE_TEMP_SECONDS = 6 * 3600
# A download that never finished stops blocking new ones after this long.
STALE_DOWNLOAD_SECONDS = 3600
NOT_INCLUDED = (
    "master key",
    "run artifacts",
    "dependency cache",
    "runner workspaces",
    "Docker images",
)
# Encrypted values that a restore tries to decrypt to check the master key.
ENCRYPTED_COLUMNS = (
    ("global_settings", "encrypted_git_credential"),
    ("repos", "encrypted_credential"),
    ("repos", "encrypted_secrets"),
    ("github_settings", "encrypted_read_token"),
    ("github_settings", "encrypted_status_token"),
    ("github_settings", "encrypted_webhook_secret"),
    ("runs", "encrypted_payload"),
)
CLI_ACTOR = "cli"


class BackupError(Exception):
    """A backup or restore that can't go ahead. The message says why, in plain words."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def backup_file_name(now: datetime | None = None) -> str:
    stamp = (now or _utc_now()).strftime("%Y%m%dT%H%M%SZ")
    return f"act-ci-backup-{stamp}.tar.gz"


def _format_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


# ---- Master key ----


def master_key_location(data_dir: Path, env_key: str | None) -> str:
    """Where this server's master key is, as shown to the admin."""
    if env_key and len(env_key.strip()) >= 16:
        return "the ACT_CI_MASTER_KEY setting"
    return str(data_dir / "master.key")


def load_existing_secret_box(data_dir: Path, env_key: str | None) -> SecretBox | None:
    """The master key the app would use, without making a new one when there's none."""
    if env_key and len(env_key.strip()) >= 16:
        return SecretBox(env_key.strip())
    key_file = data_dir / "master.key"
    if key_file.is_file():
        return SecretBox(key_file.read_text(encoding="utf-8").strip())
    return None


# ---- Data folder lock: tells a restore that Act-CI is running ----


def hold_data_dir_lock(data_dir: Path) -> IO[bytes] | None:
    """Take a shared lock on the data folder for as long as the returned file stays open.

    Any number of Act-CI processes can hold it; a restore needs it alone.
    """
    try:
        handle = open(data_dir / LOCK_FILE_NAME, "a+b")  # noqa: SIM115 - kept open on purpose
    except OSError:
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(
            f"A restore is running on {data_dir}. Start Act-CI again when it has finished."
        ) from None
    except OSError:
        handle.close()
        return None
    return handle


@contextmanager
def _exclusive_data_dir_lock(data_dir: Path) -> Iterator[None]:
    fd = os.open(str(data_dir / LOCK_FILE_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError(
                f"Act-CI is running with the data folder {data_dir}. Stop it first "
                "(for example `docker compose stop web`), then restore. Nothing was changed."
            ) from None
        yield
    finally:
        os.close(fd)


# ---- Database helpers ----


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def _schema_versions(conn: sqlite3.Connection) -> list[int]:
    try:
        rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"The database has no Act-CI schema ({exc}).") from exc
    return sorted(int(r[0]) for r in rows)


@lru_cache(maxsize=1)
def known_schema_versions() -> frozenset[int]:
    """The schema versions this version of Act-CI creates (its migrations)."""
    from act_ci.db import Database

    with tempfile.TemporaryDirectory(prefix="act-ci-schema-") as tmp:
        probe = Path(tmp) / "probe.db"
        Database(probe)
        conn = _connect(probe)
        try:
            return frozenset(_schema_versions(conn))
        finally:
            conn.close()


def _record_audit(db_path: Path, actor: str, action: str, result: str) -> None:
    """Add a line to the Activity log, straight in the database (no migrations)."""
    conn = _connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO audit_logs (created_at, source, token_id, token_name, role, action, result)
            VALUES (?, 'api', NULL, ?, NULL, ?, ?)
            """,
            (_utc_now().isoformat(), actor, action, result[:200]),
        )
    finally:
        conn.close()


def record_backup_event(db_path: Path, actor: str, action: str, result: str) -> None:
    """Best effort: a backup that worked shouldn't fail because the log couldn't be written."""
    try:
        _record_audit(db_path, actor, action, result)
    except sqlite3.Error:
        pass


def _ensure_free_space(directory: Path, needed: int) -> None:
    free = shutil.disk_usage(directory).free
    if free < needed + FREE_SPACE_MARGIN_BYTES:
        raise BackupError(
            f"Not enough free disk space in {directory}: this needs about "
            f"{_format_bytes(needed + FREE_SPACE_MARGIN_BYTES)}, and "
            f"{_format_bytes(free)} is free."
        )


def _db_size_on_disk(db_path: Path) -> int:
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += os.path.getsize(f"{db_path}{suffix}")
        except OSError:
            pass
    return total


def remove_stale_temp_dirs(data_dir: Path, max_age_seconds: float = STALE_TEMP_SECONDS) -> int:
    """Delete temp folders left by a backup or restore that was killed. Returns how many."""
    removed = 0
    cutoff = time.time() - max_age_seconds
    try:
        entries = list(data_dir.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith((BACKUP_TEMP_PREFIX, RESTORE_TEMP_PREFIX)):
            continue
        try:
            if entry.is_dir() and not entry.is_symlink() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


# ---- Making a backup ----


def _snapshot(db_path: Path, dest: Path) -> None:
    """Copy the database consistently, even while runs write to it."""
    src = _connect(db_path)
    try:
        # One read transaction: writers carry on (WAL), and the copy is a single point in time.
        src.execute("VACUUM INTO ?", (str(dest),))
    finally:
        src.close()
    snap = _connect(dest)
    try:
        snap.execute("PRAGMA journal_mode=DELETE;")
    finally:
        snap.close()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _build_manifest(snapshot: Path, box: SecretBox) -> dict[str, Any]:
    conn = _connect(snapshot)
    try:
        versions = _schema_versions(conn)
    finally:
        conn.close()
    manifest = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "act_ci_version": __version__,
        "created_at": _iso(_utc_now()),
        "schema_version": max(versions) if versions else 0,
        "schema_versions": versions,
        "database": DB_NAME,
        "database_bytes": snapshot.stat().st_size,
        "database_sha256": _sha256_file(snapshot),
        "master_key_included": False,
        "master_key_fingerprint": box.key_fingerprint(),
        "not_included": list(NOT_INCLUDED),
    }
    return _sign_manifest(manifest, box)


def _manifest_bytes_to_sign(manifest: dict[str, Any]) -> bytes:
    unsigned = {k: v for k, v in manifest.items() if k != MAC_FIELD}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def manifest_mac(manifest: dict[str, Any], box: SecretBox) -> str:
    """The manifest's signature: an HMAC-SHA256 over every other field (which include the
    database's size and SHA-256), with a key derived from the master key."""
    return hmac.new(
        box.derive_backup_mac_key(), _manifest_bytes_to_sign(manifest), hashlib.sha256
    ).hexdigest()


def _sign_manifest(manifest: dict[str, Any], box: SecretBox) -> dict[str, Any]:
    signed = dict(manifest)
    signed[MAC_FIELD] = manifest_mac(signed, box)
    return signed


def _write_archive(fileobj: IO[bytes], manifest: dict[str, Any], snapshot: Path) -> None:
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    mtime = int(time.time())
    # "w|gz" streams, so it also works on a pipe (``--out -``).
    with tarfile.open(fileobj=fileobj, mode="w|gz") as tar:
        info = tarfile.TarInfo(MANIFEST_NAME)
        info.size = len(manifest_bytes)
        info.mtime = mtime
        info.mode = 0o600
        tar.addfile(info, io.BytesIO(manifest_bytes))
        info = tarfile.TarInfo(DB_NAME)
        info.size = snapshot.stat().st_size
        info.mtime = mtime
        info.mode = 0o600
        with open(snapshot, "rb") as f:
            tar.addfile(info, f)


def _make_work_dir(data_dir: Path, prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix, dir=data_dir))


def write_backup(
    data_dir: Path, fileobj: IO[bytes], *, env_key: str | None, archive_on_same_disk: bool
) -> dict[str, Any]:
    """Write a backup archive to ``fileobj`` and return its manifest.

    The database copy is made in a temp folder in the data folder, which is always removed.
    """
    db_path = data_dir / DB_NAME
    if not db_path.is_file():
        raise BackupError(f"There's no Act-CI database at {db_path}.")
    box = load_existing_secret_box(data_dir, env_key)
    if box is None:
        raise BackupError(
            f"No master key found: there's no {data_dir / 'master.key'} and ACT_CI_MASTER_KEY "
            "isn't set. Backups are signed with the master key, so start Act-CI once (it makes "
            "one) or put the key in place, then make the backup."
        )
    size = _db_size_on_disk(db_path)
    _ensure_free_space(data_dir, size * (2 if archive_on_same_disk else 1))
    work = _make_work_dir(data_dir, BACKUP_TEMP_PREFIX)
    try:
        snapshot = work / DB_NAME
        _snapshot(db_path, snapshot)
        manifest = _build_manifest(snapshot, box)
        _write_archive(fileobj, manifest, snapshot)
        return manifest
    finally:
        shutil.rmtree(work, ignore_errors=True)


def write_backup_file(data_dir: Path, out: Path, *, env_key: str | None) -> tuple[Path, dict[str, Any]]:
    """Write a backup to ``out`` (a file, or a folder to put a dated file in)."""
    target = out / backup_file_name() if out.is_dir() else out
    if target.exists():
        raise BackupError(f"{target} already exists. Choose another name.")
    if not target.parent.is_dir():
        raise BackupError(f"The folder {target.parent} doesn't exist.")
    partial = target.with_name(f".{target.name}.partial")
    fd = os.open(str(partial), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            same_disk = _same_disk(target.parent, data_dir)
            manifest = write_backup(data_dir, f, env_key=env_key, archive_on_same_disk=same_disk)
            f.flush()
            os.fsync(f.fileno())
        os.replace(partial, target)
    except BaseException:
        try:
            os.unlink(partial)
        except OSError:
            pass
        raise
    return target, manifest


def _same_disk(a: Path, b: Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return True


def prepare_download(data_dir: Path, *, env_key: str | None) -> tuple[Path, Path, dict[str, Any]]:
    """Make a backup in a temp folder for the admin page. Returns (temp folder, file, manifest).

    The caller sends the file and then deletes the temp folder.
    """
    remove_stale_temp_dirs(data_dir)
    work = _make_work_dir(data_dir, BACKUP_TEMP_PREFIX)
    try:
        archive = work / backup_file_name()
        fd = os.open(str(archive), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            manifest = write_backup(data_dir, f, env_key=env_key, archive_on_same_disk=True)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return work, archive, manifest


class BackupGate:
    """Lets only one admin-page backup exist at a time, so they can't fill the disk.

    A download that never finished stops counting after ``stale_seconds``. Each start gets
    its own lease, so when that old download ends at last, it doesn't free a newer one's."""

    def __init__(self, stale_seconds: float = STALE_DOWNLOAD_SECONDS) -> None:
        self._lock = threading.Lock()
        self._started: float | None = None
        self._lease = 0
        self._stale_seconds = stale_seconds

    def _held(self, now: float) -> bool:
        return self._started is not None and now - self._started < self._stale_seconds

    def try_start(self) -> int | None:
        """A lease (a number above 0) to pass to ``finish``, or None if a backup is running."""
        with self._lock:
            now = time.monotonic()
            if self._held(now):
                return None
            self._started = now
            self._lease += 1
            return self._lease

    def finish(self, lease: int | None = None) -> None:
        with self._lock:
            if lease is None or lease == self._lease:
                self._started = None

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._held(time.monotonic())


# ---- Restoring a backup ----


class _LimitedTarInfo(tarfile.TarInfo):
    """Refuses long-name and extended (pax) header entries larger than MAX_TAR_HEADER_BYTES
    before tarfile reads them into memory, global pax headers (backups never have them, and
    tarfile keeps them all), and more than MAX_TAR_HEADERS such entries in one archive."""

    def _proc_member(self, tarfile_obj: Any) -> Any:
        special = (
            tarfile.GNUTYPE_LONGNAME,
            tarfile.GNUTYPE_LONGLINK,
            tarfile.GNUTYPE_SPARSE,
            tarfile.XHDTYPE,
            tarfile.XGLTYPE,
            tarfile.SOLARIS_XHDTYPE,
        )
        if self.type in special and self.size > MAX_TAR_HEADER_BYTES:
            raise BackupError("The backup has an unexpected entry (an oversized tar header).")
        if self.type == tarfile.XGLTYPE:
            raise BackupError("The backup has an unexpected entry (a global tar header).")
        if self.type in special:
            seen = getattr(tarfile_obj, "_act_ci_headers", 0) + 1
            tarfile_obj._act_ci_headers = seen
            if seen > MAX_TAR_HEADERS:
                raise BackupError("The backup has an unexpected entry (too many tar headers).")
        return super()._proc_member(tarfile_obj)


def _read_archive(
    archive: Path, work: Path, check_manifest: Callable[[dict[str, Any]], None]
) -> tuple[dict[str, Any], Path, str]:
    """Check the archive's entries and copy the database out. Returns (manifest, db, sha256).

    The manifest comes first in a backup. ``check_manifest`` checks it (its signature) before
    anything else is read, and the database must then have the size the manifest gives, so
    nothing an attacker wrote is copied to the disk."""
    manifest: dict[str, Any] | None = None
    db_file: Path | None = None
    digest = hashlib.sha256()
    try:
        tar = tarfile.open(archive, mode="r:gz", tarinfo=_LimitedTarInfo)
    except FileNotFoundError:
        raise BackupError(f"{archive} doesn't exist.") from None
    except (tarfile.TarError, OSError, EOFError, zlib.error):
        raise BackupError(
            f"{archive} isn't an Act-CI backup (not a .tar.gz file). To restore a database "
            "copied by hand, follow the manual steps in docs/vps.md."
        ) from None
    try:
        with tar:
            for member in tar:
                if member.name not in (MANIFEST_NAME, DB_NAME) or not member.isfile():
                    raise BackupError(f"The backup has an unexpected entry {member.name!r}.")
                src = tar.extractfile(member)
                if src is None:
                    raise BackupError(f"The backup entry {member.name!r} can't be read.")
                if member.name == MANIFEST_NAME:
                    if manifest is not None or member.size > MAX_MANIFEST_BYTES:
                        raise BackupError("The backup's manifest is not valid.")
                    try:
                        manifest = json.loads(src.read().decode("utf-8"))
                    except (UnicodeDecodeError, ValueError, RecursionError):
                        raise BackupError("The backup's manifest is not valid JSON.") from None
                    if not isinstance(manifest, dict):
                        raise BackupError("The backup's manifest is not valid.")
                    check_manifest(manifest)
                else:
                    if db_file is not None:
                        raise BackupError("The backup has two databases.")
                    if manifest is None:
                        raise BackupError(
                            f"{archive} has no manifest before its database, so it isn't an "
                            "Act-CI backup made by `act_ci backup` or the admin page."
                        )
                    if member.size != manifest.get("database_bytes"):
                        raise BackupError(
                            "The backup file is damaged: the database doesn't match its checksum."
                        )
                    _ensure_free_space(work, member.size)
                    db_file = work / DB_NAME
                    fd = os.open(str(db_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as out:
                        while True:
                            chunk = src.read(CHUNK_BYTES)
                            if not chunk:
                                break
                            digest.update(chunk)
                            out.write(chunk)
    except BackupError:
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error, RecursionError) as exc:
        raise BackupError(f"The backup file is damaged ({exc.__class__.__name__}).") from None
    if manifest is None:
        raise BackupError(
            f"{archive} has no manifest, so it isn't an Act-CI backup made by "
            "`act_ci backup` or the admin page."
        )
    if db_file is None:
        raise BackupError("The backup has no database.")
    return manifest, db_file, digest.hexdigest()


def _check_format(manifest: dict[str, Any]) -> None:
    if manifest.get("format") != FORMAT:
        raise BackupError("The file isn't an Act-CI backup (unknown format).")
    version = manifest.get("format_version")
    if not isinstance(version, int) or version < 1:
        raise BackupError("The backup's format is too old or unknown, so it can't be restored.")
    if version > FORMAT_VERSION:
        made_by = manifest.get("act_ci_version", "an unknown version")
        raise BackupError(
            f"The backup was made by a newer Act-CI ({made_by}). Update Act-CI to at least "
            "that version, then restore."
        )


def _check_manifest(manifest: dict[str, Any], db_file: Path, sha256: str) -> None:
    if manifest.get("format") != FORMAT:
        raise BackupError("The file isn't an Act-CI backup (unknown format).")
    version = manifest.get("format_version")
    if not isinstance(version, int) or version < 1:
        raise BackupError("The backup's format is too old or unknown, so it can't be restored.")
    made_by = manifest.get("act_ci_version", "an unknown version")
    if version > FORMAT_VERSION:
        raise BackupError(
            f"The backup was made by a newer Act-CI ({made_by}). Update Act-CI to at least "
            "that version, then restore."
        )
    if manifest.get("database") != DB_NAME:
        raise BackupError("The backup's manifest is not valid.")
    if manifest.get("database_bytes") != db_file.stat().st_size or not hmac.compare_digest(
        str(manifest.get("database_sha256", "")).encode(), sha256.encode()
    ):
        raise BackupError("The backup file is damaged: the database doesn't match its checksum.")


def _check_signature(manifest: dict[str, Any], box: SecretBox, key_location: str) -> None:
    """Refuse a backup that isn't signed with this master key, before trusting anything in it.

    The signature covers the database's SHA-256, which ``_check_manifest`` compares with the
    database read from the archive.
    """
    mac = manifest.get(MAC_FIELD)
    if not isinstance(mac, str) or not mac:
        raise BackupError(
            "The backup isn't signed, so Act-CI can't check that nobody changed it. Make a new "
            "backup with this version of Act-CI. Nothing was changed."
        )
    fingerprint = manifest.get("master_key_fingerprint")
    if isinstance(fingerprint, str) and fingerprint:
        if not hmac.compare_digest(fingerprint.encode(), box.key_fingerprint().encode()):
            raise _wrong_key(key_location)
    if not hmac.compare_digest(mac.encode(), manifest_mac(manifest, box).encode()):
        raise BackupError(
            f"The backup's signature doesn't match the master key in {key_location}: either "
            "the backup was made with another master key, or the file was changed after it "
            "was made. Don't restore a backup you can't trust. Nothing was changed."
        )


def _check_integrity(db_file: Path) -> list[int]:
    try:
        conn = _connect(db_file)
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            result = [str(r[0]) for r in rows]
            if result != ["ok"]:
                raise BackupError(f"The backup's database is damaged: {result[0][:200]}")
            return _schema_versions(conn)
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"The backup's database is damaged ({exc}).") from None


def _check_schema(versions: list[int], manifest: dict[str, Any]) -> None:
    unknown = sorted(set(versions) - known_schema_versions())
    if unknown:
        made_by = manifest.get("act_ci_version", "an unknown version")
        raise BackupError(
            f"The backup was made by a newer Act-CI ({made_by}, schema version "
            f"{max(versions)}), and this version ({__version__}) doesn't know its database "
            f"changes {unknown}. Update Act-CI to at least {made_by}, then restore."
        )


@lru_cache(maxsize=1)
def _known_schema_objects() -> frozenset[tuple[str, str]]:
    """The triggers and views this version of Act-CI creates."""
    from act_ci.db import Database

    with tempfile.TemporaryDirectory(prefix="act-ci-schema-") as tmp:
        probe = Path(tmp) / "probe.db"
        Database(probe)
        conn = _connect(probe)
        try:
            return _schema_objects(conn)
        finally:
            conn.close()


def _schema_objects(conn: sqlite3.Connection) -> frozenset[tuple[str, str]]:
    rows = conn.execute(
        "SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'view')"
    ).fetchall()
    return frozenset((str(r[0]), str(r[1])) for r in rows)


def _check_schema_objects(db_file: Path) -> None:
    """Refuse triggers and views Act-CI doesn't make: they would run inside the live app."""
    try:
        conn = _connect(db_file)
        try:
            extra = sorted(_schema_objects(conn) - _known_schema_objects())
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"The backup's database is damaged ({exc}).") from None
    if extra:
        kind, name = extra[0]
        raise BackupError(
            f"The backup's database has a {kind} Act-CI doesn't make ({name!r}). "
            "Nothing was changed."
        )


def _first_encrypted_value(conn: sqlite3.Connection) -> str | None:
    for table, column in ENCRYPTED_COLUMNS:
        try:
            row = conn.execute(
                f"SELECT {column} FROM {table} WHERE {column} != '' LIMIT 1"  # noqa: S608 - fixed names
            ).fetchone()
        except sqlite3.OperationalError:
            continue
        if row and row[0]:
            return str(row[0])
    return None


def _wrong_key(key_location: str) -> BackupError:
    return BackupError(
        f"The master key in {key_location} can't decrypt this backup's secrets: it was made "
        "with another master key. Put that key in place (the master.key file, or "
        "ACT_CI_MASTER_KEY), then restore again. Nothing was changed."
    )


def _check_key(
    db_file: Path, box: SecretBox, manifest: dict[str, Any], key_location: str
) -> None:
    wrong_key = _wrong_key(key_location)
    fingerprint = manifest.get("master_key_fingerprint")
    if isinstance(fingerprint, str) and fingerprint:
        if not hmac.compare_digest(fingerprint.encode(), box.key_fingerprint().encode()):
            raise wrong_key
    conn = _connect(db_file)
    try:
        sample = _first_encrypted_value(conn)
    finally:
        conn.close()
    if sample:
        try:
            box.decrypt_str(sample)
        except (InvalidToken, ValueError):
            raise wrong_key from None


def _migrate_copy(db_file: Path) -> None:
    """Open the copy with this version's migrations, then leave it as one plain file."""
    from act_ci.db import Database

    try:
        Database(db_file)
    except sqlite3.Error as exc:
        raise BackupError(f"This version of Act-CI can't open the backup's database ({exc}).") from None
    conn = _connect(db_file)
    try:
        conn.execute("PRAGMA journal_mode=DELETE;")
    finally:
        conn.close()


def _drop_missing_artifacts(db_file: Path, data_dir: Path) -> int:
    """Backups have no artifact files (ACT-36): drop rows for files this data folder lacks."""
    from act_ci.artifacts import prune_missing_files

    conn = _connect(db_file)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            dropped = prune_missing_files(conn, data_dir / "artifacts")
            conn.execute("COMMIT;")
        except BaseException:
            conn.execute("ROLLBACK;")
            raise
    except sqlite3.Error as exc:
        raise BackupError(f"Couldn't check the backup's artifact list ({exc}).") from None
    finally:
        conn.close()
    return dropped


def _before_restore_path(data_dir: Path) -> Path:
    """Where the old database goes: ``act_ci.db.before-restore-<time>``, never over an
    earlier one (two restores in the same second)."""
    base = f"{DB_NAME}.before-restore-{_utc_now().strftime('%Y%m%dT%H%M%SZ')}"
    path = data_dir / base
    n = 1
    while any(Path(f"{path}{suffix}").exists() for suffix in ("", "-wal", "-shm")):
        n += 1
        path = data_dir / f"{base}-{n}"
    return path


def restore_backup(archive: Path, data_dir: Path, *, env_key: str | None) -> dict[str, Any]:
    """Replace the database in ``data_dir`` with the one in ``archive``.

    Every check runs on a copy first. The old database is kept next to the new one as
    ``act_ci.db.before-restore-<time>``. Returns the manifest plus ``previous_database``.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    with _exclusive_data_dir_lock(data_dir):
        box = load_existing_secret_box(data_dir, env_key)
        if box is None:
            raise BackupError(
                f"No master key found: there's no {data_dir / 'master.key'} and "
                "ACT_CI_MASTER_KEY isn't set. Put the master key from the server the backup "
                "was made on in place first. Nothing was changed."
            )
        work = _make_work_dir(data_dir, RESTORE_TEMP_PREFIX)
        try:
            key_location = master_key_location(data_dir, env_key)

            def check_signed(manifest: dict[str, Any]) -> None:
                _check_format(manifest)
                _check_signature(manifest, box, key_location)

            manifest, db_file, sha256 = _read_archive(archive, work, check_signed)
            _check_manifest(manifest, db_file, sha256)
            versions = _check_integrity(db_file)
            _check_schema(versions, manifest)
            _check_key(db_file, box, manifest, key_location)
            _check_schema_objects(db_file)
            _migrate_copy(db_file)
            artifacts_dropped = _drop_missing_artifacts(db_file, data_dir)
            _record_audit(
                db_file, CLI_ACTOR, "backup.restore", f"ok:{manifest.get('created_at', '')}"
            )

            target = data_dir / DB_NAME
            previous: Path | None = None
            kept_aside = _before_restore_path(data_dir)
            if target.exists():
                previous = kept_aside
                os.replace(target, previous)
            # Also when the database file itself is gone: SQLite would apply an old write-ahead
            # log left next to it to the restored database.
            for suffix in ("-wal", "-shm"):
                side = Path(f"{target}{suffix}")
                if side.exists():
                    os.replace(side, Path(f"{kept_aside}{suffix}"))
            os.replace(db_file, target)
            os.chmod(target, 0o600)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    result = dict(manifest)
    result["previous_database"] = str(previous) if previous else None
    result["artifact_files_dropped"] = artifacts_dropped
    return result


# ---- Command line: python -m act_ci backup|restore ----


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m act_ci")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser(
        "backup",
        help="Write a consistent backup of the database (safe while runs are active).",
        description=(
            "Write a backup of the Act-CI database. The master key is NOT included: "
            "back it up separately."
        ),
    )
    b.add_argument(
        "--out",
        required=True,
        help="File or folder to write the backup to, or - for standard output.",
    )
    r = sub.add_parser(
        "restore",
        help="Replace the database with a backup. Stop Act-CI first.",
        description=(
            "Restore a backup made by `backup`. Act-CI must be stopped. The master key "
            "the backup was made with must already be in place."
        ),
    )
    r.add_argument("path", help="The backup file (.tar.gz).")
    return parser


def cli_main(argv: list[str]) -> int:
    from act_ci.config import load_settings

    args = _parser().parse_args(argv)
    settings = load_settings()
    data_dir = settings.data_dir
    env_key = settings.master_key_env
    key_location = master_key_location(data_dir, env_key)
    try:
        if args.command == "backup":
            return _cli_backup(args.out, data_dir, env_key, key_location)
        return _cli_restore(Path(args.path), data_dir, env_key)
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as exc:
        print(f"error: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 1


def _cli_backup(out: str, data_dir: Path, env_key: str | None, key_location: str) -> int:
    db_path = data_dir / DB_NAME
    try:
        if out == "-":
            if sys.stdout.isatty():
                raise BackupError("Send the backup to a file, for example: --out - > backup.tar.gz")
            manifest = write_backup(
                data_dir, sys.stdout.buffer, env_key=env_key, archive_on_same_disk=False
            )
            sys.stdout.buffer.flush()
            where = "standard output"
        else:
            path, manifest = write_backup_file(data_dir, Path(out), env_key=env_key)
            where = str(path)
    except (BackupError, OSError, sqlite3.Error) as exc:
        if db_path.is_file():
            record_backup_event(
                db_path, CLI_ACTOR, "backup.create", f"error:{exc.__class__.__name__}"
            )
        raise
    record_backup_event(db_path, CLI_ACTOR, "backup.create", "ok")
    print(
        f"Backup written to {where} (Act-CI {manifest['act_ci_version']}, schema "
        f"{manifest['schema_version']}).\n"
        f"The master key is NOT in the backup. Keep a copy of it somewhere safe: {key_location}.",
        file=sys.stderr,
    )
    return 0


def _cli_restore(path: Path, data_dir: Path, env_key: str | None) -> int:
    result = restore_backup(path, data_dir, env_key=env_key)
    lines = [
        f"Restored the backup from {result.get('created_at', '?')} "
        f"(Act-CI {result.get('act_ci_version', '?')}) into {data_dir / DB_NAME}.",
    ]
    if result["previous_database"]:
        lines.append(
            f"The old database is kept as {result['previous_database']}; delete it once "
            "everything works."
        )
    if result.get("artifact_files_dropped"):
        lines.append(
            f"{result['artifact_files_dropped']} kept artifact file(s) aren't in this data folder "
            "(backups don't include them), so they were removed from the run pages."
        )
    lines.append("Start Act-CI again. Runs that were active when the backup was made show as failed.")
    print("\n".join(lines), file=sys.stderr)
    return 0
