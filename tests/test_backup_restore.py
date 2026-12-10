"""Level 1 tests for built-in backup and restore (ACT-40)."""

from __future__ import annotations

import gc
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import backup
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.db import Database
from act_ci.security import SecretBox
from tests.spa_build import INDEX_MARKER, serve_fake_build
from tests.test_schema_upgrade import _make_0_2_1_database

KEY = "backup-test-master-key-0123456789abcdef"
OTHER_KEY = "another-master-key-0123456789abcdef0000"


def _settings(data_dir: Path, key: str | None = KEY, **extra: Any) -> Settings:
    return Settings(
        data_dir=data_dir,
        host="127.0.0.1",
        port=8080,
        docker_host="unix:///nonexistent/docker.sock",
        act_binary="act",
        git_binary="git",
        docker_binary="nonexistent-docker-cli",
        master_key_env=key,
        csrf_secret_env=None,
        allow_local_repos=True,
        prune_interval_seconds=0,
        prune_until="168h",
        enable_worker=False,
        check_live_host_ram=False,
        **extra,
    )


def _app_with_secrets(data_dir: Path, key: str | None = KEY):
    app = create_app(_settings(data_dir, key))
    svc = app.state.service
    svc.create_repo_admin(
        name="app",
        git_url="https://github.com/example/app.git",
        credential_type="token",
        credential_value="ghp_repo_credential",
        secrets_dict={"DEPLOY_TOKEN": "s3cret-value"},
    )
    return app


def _close(app: Any) -> None:
    """Let go of the app's data folder lock, like a stopped server."""
    lock = getattr(app.state, "data_dir_lock", None)
    if lock is not None:
        lock.close()


def _temp_leftovers(data_dir: Path) -> list[str]:
    return sorted(
        p.name
        for p in data_dir.iterdir()
        if p.name.startswith((backup.BACKUP_TEMP_PREFIX, backup.RESTORE_TEMP_PREFIX))
        or p.name.endswith(".partial")
    )


def _make_backup(data_dir: Path, out_dir: Path, key: str | None = KEY) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path, _ = backup.write_backup_file(data_dir, out_dir, env_key=key)
    return path


def _read_entries(archive: Path) -> dict[str, bytes]:
    with tarfile.open(archive, "r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar}  # type: ignore[union-attr]


def _write_entries(archive: Path, entries: list[tuple[str, bytes]]) -> None:
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def _rewrite(
    src: Path,
    dst: Path,
    *,
    manifest_changes: dict[str, Any] | None = None,
    db_bytes: bytes | None = None,
    fix_checksum: bool = True,
    sign_key: str | None = KEY,
) -> None:
    """Change a backup. ``sign_key`` signs the result like a backup made with that master key,
    so tests can reach the checks after the signature; None leaves the old signature."""
    import hashlib

    entries = _read_entries(src)
    manifest = json.loads(entries[backup.MANIFEST_NAME])
    db = entries[backup.DB_NAME] if db_bytes is None else db_bytes
    if fix_checksum:
        manifest["database_bytes"] = len(db)
        manifest["database_sha256"] = hashlib.sha256(db).hexdigest()
    manifest.update(manifest_changes or {})
    if sign_key is not None:
        manifest[backup.MAC_FIELD] = backup.manifest_mac(manifest, SecretBox(sign_key))
    _write_entries(
        dst, [(backup.MANIFEST_NAME, json.dumps(manifest).encode()), (backup.DB_NAME, db)]
    )


def _restore_dir(tmp_path: Path, key: str | None = KEY) -> Path:
    """A fresh data folder with the master key in master.key."""
    target = tmp_path / "restored"
    target.mkdir()
    if key:
        (target / "master.key").write_text(key + "\n")
    return target


def _decrypted_secrets(data_dir: Path) -> dict[str, str]:
    app = create_app(_settings(data_dir, key=None))
    try:
        repo = app.state.db.get_repo_by_name("app")
        assert repo is not None
        return app.state.secret_box.decrypt_dict(repo["encrypted_secrets"])
    finally:
        _close(app)


# ---- Backup while runs are writing, then restore ----


def test_backup_during_writes_restores_to_a_working_database(tmp_path: Path) -> None:
    source = tmp_path / "source"
    app = _app_with_secrets(source)
    db: Database = app.state.db

    stop = threading.Event()
    written = [0]

    def keep_writing() -> None:  # a run writing logs while the backup is made
        while not stop.is_set():
            db.append_audit(
                source="api", token_id=None, token_name="writer", role=None,
                action="runs.log", result="ok",
            )
            written[0] += 1

    writer = threading.Thread(target=keep_writing)
    writer.start()
    # And a write transaction that is open (not committed) during the whole backup.
    open_tx = sqlite3.connect(str(source / "act_ci.db"), timeout=30, isolation_level=None)
    try:
        while written[0] < 20:
            time.sleep(0.01)
        open_tx.execute("BEGIN IMMEDIATE")
        open_tx.execute(
            "INSERT INTO audit_logs (created_at, source, token_name, action, result) "
            "VALUES ('x', 'api', 'uncommitted', 'never', 'ok')"
        )
        archive = _make_backup(source, tmp_path / "backups")
        open_tx.execute("COMMIT")
    finally:
        stop.set()
        writer.join()
        open_tx.close()
    _close(app)

    assert archive.stat().st_mode & 0o777 == 0o600
    entries = _read_entries(archive)
    assert sorted(entries) == [backup.DB_NAME, backup.MANIFEST_NAME]
    manifest = json.loads(entries[backup.MANIFEST_NAME])
    assert manifest["format"] == "act-ci-backup"
    assert manifest["master_key_included"] is False
    assert manifest["schema_version"] == max(backup.known_schema_versions())
    assert manifest["act_ci_version"]
    assert KEY.encode() not in entries[backup.DB_NAME]
    assert KEY.encode() not in entries[backup.MANIFEST_NAME]
    assert _temp_leftovers(source) == []

    target = _restore_dir(tmp_path)
    result = backup.restore_backup(archive, target, env_key=None)
    assert result["previous_database"] is None
    assert _temp_leftovers(target) == []

    # Opens with this version's migrations and decrypts the secrets with the key.
    assert _decrypted_secrets(target) == {"DEPLOY_TOKEN": "s3cret-value"}
    conn = sqlite3.connect(str(target / "act_ci.db"))
    try:
        actions = [r[0] for r in conn.execute("SELECT token_name FROM audit_logs")]
        restored = conn.execute(
            "SELECT result FROM audit_logs WHERE action = 'backup.restore'"
        ).fetchall()
    finally:
        conn.close()
    assert "writer" in actions  # committed writes before the snapshot are in it
    assert "uncommitted" not in actions  # the open transaction isn't
    assert len(restored) == 1 and restored[0][0].startswith("ok:")


def test_restore_keeps_the_old_database_aside(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    archive = _make_backup(source, tmp_path / "backups")

    target = _restore_dir(tmp_path)
    old = create_app(_settings(target, key=None))
    old.state.service.create_repo_admin(
        name="only-in-old", git_url="https://github.com/example/old.git", credential_type="none"
    )
    _close(old)
    del old
    gc.collect()

    result = backup.restore_backup(archive, target, env_key=None)
    previous = Path(result["previous_database"])
    assert previous.parent == target and previous.name.startswith("act_ci.db.before-restore-")
    assert Database(previous).get_repo_by_name("only-in-old") is not None
    assert Database(target / "act_ci.db").get_repo_by_name("only-in-old") is None
    assert (target / "act_ci.db").stat().st_mode & 0o777 == 0o600


def test_older_schema_backup_is_upgraded_on_restore(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _make_0_2_1_database(source / "act_ci.db")
    (source / "master.key").write_text(KEY)
    archive = _make_backup(source, tmp_path / "backups", key=None)
    manifest = json.loads(_read_entries(archive)[backup.MANIFEST_NAME])
    assert manifest["schema_version"] == 7

    target = _restore_dir(tmp_path)
    backup.restore_backup(archive, target, env_key=None)
    conn = sqlite3.connect(str(target / "act_ci.db"))
    try:
        versions = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    finally:
        conn.close()
    assert versions == set(backup.known_schema_versions())


# ---- Master key ----


def test_wrong_master_key_is_refused_and_nothing_changes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    archive = _make_backup(source, tmp_path / "backups")

    target = _restore_dir(tmp_path, key=OTHER_KEY)
    with pytest.raises(backup.BackupError, match="another master key"):
        backup.restore_backup(archive, target, env_key=None)
    assert not (target / "act_ci.db").exists()
    assert _temp_leftovers(target) == []

    # Without the key ID in the manifest, decrypting a stored secret still catches it.
    no_id = tmp_path / "no-id.tar.gz"
    _rewrite(archive, no_id, manifest_changes={"master_key_fingerprint": None})
    with pytest.raises(backup.BackupError, match="another master key"):
        backup.restore_backup(no_id, target, env_key=None)
    with pytest.raises(backup.BackupError, match="another master key"):
        backup.restore_backup(no_id, target, env_key=OTHER_KEY)
    # The right key from the setting works.
    backup.restore_backup(no_id, target, env_key=KEY)


def test_restore_without_any_master_key_is_refused_and_makes_no_key(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    archive = _make_backup(source, tmp_path / "backups")
    target = _restore_dir(tmp_path, key=None)
    with pytest.raises(backup.BackupError, match="No master key found"):
        backup.restore_backup(archive, target, env_key=None)
    assert not (target / "master.key").exists()
    assert not (target / "act_ci.db").exists()


def test_backup_never_contains_the_master_key_file(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source, key=None))  # key generated into master.key
    key = (source / "master.key").read_text().strip()
    archive = _make_backup(source, tmp_path / "backups", key=None)
    raw = archive.read_bytes()
    entries = _read_entries(archive)
    assert "master.key" not in entries
    for data in [raw, *entries.values()]:
        assert key.encode() not in data
    manifest = json.loads(entries[backup.MANIFEST_NAME])
    assert manifest["master_key_fingerprint"] == SecretBox(key).key_fingerprint()


# ---- Damaged, older and newer backups ----


@pytest.fixture
def good_archive(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    return _make_backup(source, tmp_path / "backups")


def _assert_refused(archive: Path, target: Path, match: str) -> None:
    with pytest.raises(backup.BackupError, match=match):
        backup.restore_backup(archive, target, env_key=None)
    assert not (target / "act_ci.db").exists()
    assert _temp_leftovers(target) == []


def test_damaged_backups_are_refused(tmp_path: Path, good_archive: Path) -> None:
    target = _restore_dir(tmp_path)

    truncated = tmp_path / "truncated.tar.gz"
    truncated.write_bytes(good_archive.read_bytes()[: good_archive.stat().st_size // 2])
    _assert_refused(truncated, target, "damaged|isn't an Act-CI backup")

    db = bytearray(_read_entries(good_archive)[backup.DB_NAME])
    wrong_sum = tmp_path / "wrong-sum.tar.gz"
    flipped = bytes(db[:5000]) + bytes(b ^ 0xFF for b in db[5000:5100]) + bytes(db[5100:])
    _rewrite(good_archive, wrong_sum, db_bytes=flipped, fix_checksum=False)
    _assert_refused(wrong_sum, target, "checksum")

    # Damaged pages with a matching checksum: SQLite's integrity check catches it.
    page = 4096
    broken = bytearray(db)
    for i in range(page * 2, min(len(broken), page * 6)):
        broken[i] = 0x5A
    bad_db = tmp_path / "bad-db.tar.gz"
    _rewrite(good_archive, bad_db, db_bytes=bytes(broken))
    _assert_refused(bad_db, target, "damaged")

    not_sqlite = tmp_path / "not-sqlite.tar.gz"
    _rewrite(good_archive, not_sqlite, db_bytes=b"hello" * 1000)
    _assert_refused(not_sqlite, target, "damaged")


def test_files_that_are_not_act_ci_backups_are_refused(
    tmp_path: Path, good_archive: Path
) -> None:
    target = _restore_dir(tmp_path)
    plain_db = tmp_path / "act_ci.db"
    plain_db.write_bytes(_read_entries(good_archive)[backup.DB_NAME])
    _assert_refused(plain_db, target, "isn't an Act-CI backup")

    entries = _read_entries(good_archive)
    no_manifest = tmp_path / "no-manifest.tar.gz"
    _write_entries(no_manifest, [(backup.DB_NAME, entries[backup.DB_NAME])])
    _assert_refused(no_manifest, target, "no manifest")

    sneaky = tmp_path / "sneaky.tar.gz"
    _write_entries(
        sneaky,
        [
            (backup.MANIFEST_NAME, entries[backup.MANIFEST_NAME]),
            ("../master.key", b"x"),
            (backup.DB_NAME, entries[backup.DB_NAME]),
        ],
    )
    _assert_refused(sneaky, target, "unexpected entry")
    assert not (tmp_path / "master.key").exists()

    other_format = tmp_path / "other.tar.gz"
    _rewrite(good_archive, other_format, manifest_changes={"format": "something-else"})
    _assert_refused(other_format, target, "unknown format")

    _assert_refused(tmp_path / "missing.tar.gz", target, "doesn't exist")


def test_older_and_newer_backup_formats_are_refused(tmp_path: Path, good_archive: Path) -> None:
    target = _restore_dir(tmp_path)
    older = tmp_path / "older.tar.gz"
    _rewrite(good_archive, older, manifest_changes={"format_version": 0})
    _assert_refused(older, target, "too old or unknown")

    newer = tmp_path / "newer.tar.gz"
    _rewrite(
        good_archive, newer, manifest_changes={"format_version": 2, "act_ci_version": "9.0.0"}
    )
    _assert_refused(newer, target, r"newer Act-CI \(9\.0\.0\)")


def test_newer_schema_backup_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    conn = sqlite3.connect(str(source / "act_ci.db"))
    conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (999, 'x')")
    conn.commit()
    conn.close()
    archive = _make_backup(source, tmp_path / "backups")
    assert json.loads(_read_entries(archive)[backup.MANIFEST_NAME])["schema_version"] == 999

    target = _restore_dir(tmp_path)
    _assert_refused(archive, target, r"newer Act-CI.*\[999\]")


# ---- Running server, temp files and disk space ----


def test_restore_is_refused_while_act_ci_runs_on_the_data_folder(
    tmp_path: Path, good_archive: Path
) -> None:
    target = _restore_dir(tmp_path)
    running = create_app(_settings(target, key=None))
    with pytest.raises(backup.BackupError, match="Act-CI is running"):
        backup.restore_backup(good_archive, target, env_key=None)
    assert Database(target / "act_ci.db").get_repo_by_name("app") is None
    _close(running)
    backup.restore_backup(good_archive, target, env_key=None)


def test_app_refuses_to_start_during_a_restore(tmp_path: Path) -> None:
    target = _restore_dir(tmp_path)
    with backup._exclusive_data_dir_lock(target):
        with pytest.raises(RuntimeError, match="restore is running"):
            create_app(_settings(target, key=None))


def test_failed_backup_removes_its_temp_files(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    out = tmp_path / "backups"
    out.mkdir()

    def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(backup, "_write_archive", boom)
    with pytest.raises(OSError):
        backup.write_backup_file(source, out / "b.tar.gz", env_key=KEY)
    assert _temp_leftovers(source) == []
    assert list(out.iterdir()) == []
    with pytest.raises(OSError):
        backup.prepare_download(source, env_key=KEY)
    assert _temp_leftovers(source) == []


def test_backup_refuses_when_the_disk_is_nearly_full(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    usage = type("Usage", (), {"free": 1024, "total": 1, "used": 1})
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _p: usage)
    with pytest.raises(backup.BackupError, match="Not enough free disk space"):
        backup.write_backup_file(source, tmp_path / "b.tar.gz", env_key=KEY)
    assert _temp_leftovers(source) == []
    assert not (tmp_path / "b.tar.gz").exists()


def test_stale_temp_folders_are_removed(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    old = data / f"{backup.BACKUP_TEMP_PREFIX}old"
    new = data / f"{backup.RESTORE_TEMP_PREFIX}new"
    keep = data / "slots"
    for d in (old, new, keep):
        d.mkdir()
    past = time.time() - backup.STALE_TEMP_SECONDS - 60
    os.utime(old, (past, past))
    os.utime(keep, (past, past))
    assert backup.remove_stale_temp_dirs(data) == 1
    assert not old.exists() and new.exists() and keep.exists()


def test_existing_backup_file_is_not_overwritten(tmp_path: Path, good_archive: Path) -> None:
    with pytest.raises(backup.BackupError, match="already exists"):
        backup.write_backup_file(tmp_path / "source", good_archive, env_key=KEY)


# ---- Command line ----


def _cli_env(monkeypatch, data_dir: Path, key: str | None = KEY) -> None:
    monkeypatch.setenv("ACT_CI_DATA_DIR", str(data_dir))
    if key:
        monkeypatch.setenv("ACT_CI_MASTER_KEY", key)
    else:
        monkeypatch.delenv("ACT_CI_MASTER_KEY", raising=False)


def test_cli_backup_and_restore(tmp_path: Path, monkeypatch, capsys) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    out = tmp_path / "backups"
    out.mkdir()
    _cli_env(monkeypatch, source)
    assert backup.cli_main(["backup", "--out", str(out)]) == 0
    err = capsys.readouterr().err
    assert "master key is NOT in the backup" in err
    assert "ACT_CI_MASTER_KEY" in err
    (archive,) = list(out.iterdir())
    assert re.fullmatch(r"act-ci-backup-\d{8}T\d{6}Z\.tar\.gz", archive.name)

    conn = sqlite3.connect(str(source / "act_ci.db"))
    rows = conn.execute(
        "SELECT token_name, action, result FROM audit_logs WHERE action = 'backup.create'"
    ).fetchall()
    conn.close()
    assert rows == [("cli", "backup.create", "ok")]

    target = _restore_dir(tmp_path)
    _cli_env(monkeypatch, target, key=None)
    assert backup.cli_main(["restore", str(archive)]) == 0
    assert "Restored the backup" in capsys.readouterr().err
    assert _decrypted_secrets(target) == {"DEPLOY_TOKEN": "s3cret-value"}

    # Errors are short messages and exit code 1, not tracebacks.
    other = tmp_path / "other"
    other.mkdir()
    (other / "master.key").write_text(OTHER_KEY)
    _cli_env(monkeypatch, other, key=None)
    assert backup.cli_main(["restore", str(archive)]) == 1
    assert capsys.readouterr().err.startswith("error: The master key in ")


def test_python_dash_m_backup_to_standard_output(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACT_CI_")}
    env.update({"ACT_CI_DATA_DIR": str(source), "ACT_CI_MASTER_KEY": KEY})
    src_dir = str(Path(backup.__file__).resolve().parents[1])
    env["PYTHONPATH"] = src_dir + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "act_ci", "backup", "--out", "-"],
        env=env, capture_output=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    archive = tmp_path / "piped.tar.gz"
    archive.write_bytes(proc.stdout)
    assert sorted(_read_entries(archive)) == [backup.DB_NAME, backup.MANIFEST_NAME]
    backup.restore_backup(archive, _restore_dir(tmp_path), env_key=None)


# ---- Admin page ----


def _page_app(data_dir: Path, folder: Path):
    """An app with secrets whose page URLs serve the fake React build."""
    app = _app_with_secrets(data_dir)
    serve_fake_build(app, folder)
    return app


def _csrf(client: TestClient) -> str:
    """The CSRF token the React app sends with the download form (from /admin/api/session)."""
    resp = client.get("/admin/api/session")
    assert resp.status_code == 200
    return resp.json()["csrf_token"]


def test_admin_page_downloads_a_backup_and_logs_it(tmp_path: Path) -> None:
    source = tmp_path / "source"
    app = _page_app(source, tmp_path / "spa")
    with TestClient(app) as client:
        page = client.get("/backup")
        assert page.status_code == 200 and INDEX_MARKER in page.text
        info = client.get("/admin/api/backup").json()
        assert "master key" in info["not_included"]
        assert info["key_from_env"] is True
        assert "ACT_CI_MASTER_KEY" in info["key_location"]
        assert info["key_id"] == app.state.secret_box.key_fingerprint()[:16]
        assert info["busy"] is False
        assert KEY not in client.get("/admin/api/backup").text

        resp = client.post("/backup/download", data={"csrf_token": _csrf(client)})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/gzip"
        assert resp.headers["cache-control"] == "no-store"
        assert re.fullmatch(
            r'attachment; filename="act-ci-backup-\d{8}T\d{6}Z\.tar\.gz"',
            resp.headers["content-disposition"],
        )
        archive = tmp_path / "downloaded.tar.gz"
        archive.write_bytes(resp.content)
        assert _temp_leftovers(source) == []
        assert not app.state.backup_gate.busy

        entries = app.state.db.list_audit_logs()
        assert any(
            e["action"] == "backup.download" and e["result"] == "ok"
            and e["token_name"] == "admin-ui"
            for e in entries
        )
        activity = client.get("/admin/api/activity").json()["entries"]
        assert any(e["action"] == "backup.download" and e["result"] == "ok" for e in activity)
    _close(app)

    target = _restore_dir(tmp_path)
    backup.restore_backup(archive, target, env_key=None)
    assert _decrypted_secrets(target) == {"DEPLOY_TOKEN": "s3cret-value"}


def test_download_needs_post_and_a_csrf_token(tmp_path: Path) -> None:
    app = _page_app(tmp_path / "source", tmp_path / "spa")
    with TestClient(app) as client:
        token = _csrf(client)
        assert client.get("/backup/download").status_code == 405
        assert client.post("/backup/download", data={}).status_code == 403
        assert client.post("/backup/download", data={"csrf_token": "forged"}).status_code == 403
        cross = client.post(
            "/backup/download",
            data={"csrf_token": token},
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        assert cross.status_code == 403
    # A token is bound to its session cookie: another browser's token is refused.
    with TestClient(app) as other:
        assert other.post("/backup/download", data={"csrf_token": token}).status_code == 403
    assert _temp_leftovers(tmp_path / "source") == []
    assert not any(e["action"] == "backup.download" for e in app.state.db.list_audit_logs())
    _close(app)


def test_download_is_admin_only(tmp_path: Path) -> None:
    app = _page_app(tmp_path / "source", tmp_path / "spa")
    _, op_token = app.state.service.create_token(name="agent", role="operator")
    bearer_headers = {"Authorization": f"Bearer {op_token}"}
    with TestClient(app) as client:
        token = _csrf(client)
        bearer = client.post("/backup/download", data={"csrf_token": token}, headers=bearer_headers)
        assert bearer.status_code == 403
        assert client.get("/backup", headers=bearer_headers).status_code == 403
        assert client.get("/admin/api/backup", headers=bearer_headers).status_code == 403
    # Without a password, only this computer can open the admin pages.
    with TestClient(app, client=("203.0.113.9", 4000)) as remote:
        assert remote.get("/backup").status_code == 403
        assert remote.get("/admin/api/backup").status_code == 403
        assert remote.post("/backup/download", data={"csrf_token": token}).status_code == 403
    _close(app)

    protected = create_app(
        _settings(tmp_path / "pw", admin_password_env="correct-horse-battery-staple")
    )
    serve_fake_build(protected, tmp_path / "spa-pw")
    with TestClient(protected) as client:
        page = client.get("/backup", follow_redirects=False)
        assert page.status_code == 303 and page.headers["location"].startswith("/login")
        assert client.get("/admin/api/backup").status_code == 401
        login = client.get("/login")
        m = re.search(r'name="csrf_token" value="([^"]+)"', login.text)
        assert m
        resp = client.post("/backup/download", data={"csrf_token": m.group(1)})
        assert resp.status_code == 401
    _close(protected)


def test_only_one_download_at_a_time(tmp_path: Path) -> None:
    source = tmp_path / "source"
    app = _page_app(source, tmp_path / "spa")
    gate: backup.BackupGate = app.state.backup_gate
    with TestClient(app) as client:
        token = _csrf(client)
        assert gate.try_start()  # another download is still being sent
        resp = client.post(
            "/backup/download", data={"csrf_token": token}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/backup?flash=")
        assert "already+being+made" in resp.headers["location"]
        assert client.get("/admin/api/backup").json()["busy"] is True
        gate.finish()
        assert client.get("/admin/api/backup").json()["busy"] is False
        assert client.post("/backup/download", data={"csrf_token": token}).status_code == 200
    results = [e["result"] for e in app.state.db.list_audit_logs() if e["action"] == "backup.download"]
    assert sorted(results) == ["denied:busy", "ok"]
    assert _temp_leftovers(source) == []
    _close(app)


def test_a_stuck_download_stops_blocking_after_a_while() -> None:
    gate = backup.BackupGate(stale_seconds=0.05)
    assert gate.try_start()
    assert not gate.try_start()
    time.sleep(0.06)
    assert gate.try_start()


def test_failed_download_shows_why_and_frees_the_gate(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    app = _page_app(source, tmp_path / "spa")
    usage = type("Usage", (), {"free": 1024, "total": 1, "used": 1})
    with TestClient(app) as client:
        token = _csrf(client)
        monkeypatch.setattr(backup.shutil, "disk_usage", lambda _p: usage)
        resp = client.post(
            "/backup/download", data={"csrf_token": token}, follow_redirects=False
        )
        assert resp.status_code == 303 and "Not+enough+free+disk+space" in resp.headers["location"]
    assert not app.state.backup_gate.busy
    assert _temp_leftovers(source) == []
    assert any(
        e["action"] == "backup.download" and e["result"].startswith("error:")
        for e in app.state.db.list_audit_logs()
    )
    _close(app)


# ---- Review 4: signed backups, hostile archives, dropped downloads ----


def _repack_db(archive: Path, out: Path, mutate: Any) -> None:
    """Change the backup's database the way someone with write access to the backup storage
    (but not the master key) could: recompute the checksum, keep the old signature."""
    import hashlib

    entries = _read_entries(archive)
    work = out.parent / f"{out.name}-work.db"
    work.write_bytes(entries[backup.DB_NAME])
    conn = sqlite3.connect(work)
    mutate(conn)
    conn.commit()
    conn.close()
    data = work.read_bytes()
    manifest = json.loads(entries[backup.MANIFEST_NAME])
    manifest["database_bytes"] = len(data)
    manifest["database_sha256"] = hashlib.sha256(data).hexdigest()
    _write_entries(out, [(backup.MANIFEST_NAME, json.dumps(manifest).encode()), (backup.DB_NAME, data)])


def test_changed_backup_is_refused(tmp_path: Path) -> None:
    """B1: a planted token, a changed Git URL and a trigger, with a fixed-up checksum."""
    from act_ci.security import generate_api_token

    data_dir = tmp_path / "data"
    app = _app_with_secrets(data_dir)
    _close(app)
    archive = _make_backup(data_dir, tmp_path / "out")
    _raw, token_hash, prefix = generate_api_token()

    def plant(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO tokens (name, role, token_hash, token_prefix, created_at) "
            "VALUES ('backdoor', 'operator', ?, ?, '2026-01-01T00:00:00Z')",
            (token_hash, prefix),
        )
        conn.execute("UPDATE repos SET git_url = 'https://evil.example/steal.git' WHERE name = 'app'")

    tampered = tmp_path / "tampered.tar.gz"
    _repack_db(archive, tampered, plant)
    before = (data_dir / backup.DB_NAME).read_bytes()
    with pytest.raises(backup.BackupError, match="signature doesn't match"):
        backup.restore_backup(tampered, data_dir, env_key=KEY)
    assert (data_dir / backup.DB_NAME).read_bytes() == before
    assert _temp_leftovers(data_dir) == []

    # Changing a manifest field breaks the signature too.
    renamed = tmp_path / "renamed.tar.gz"
    _rewrite(archive, renamed, manifest_changes={"created_at": "2020-01-01T00:00:00Z"}, sign_key=None)
    with pytest.raises(backup.BackupError, match="signature doesn't match"):
        backup.restore_backup(renamed, data_dir, env_key=KEY)

    # A backup without a signature (made before backups were signed) is refused.
    unsigned = tmp_path / "unsigned.tar.gz"
    manifest = json.loads(_read_entries(archive)[backup.MANIFEST_NAME])
    del manifest[backup.MAC_FIELD]
    _write_entries(
        unsigned,
        [(backup.MANIFEST_NAME, json.dumps(manifest).encode()),
         (backup.DB_NAME, _read_entries(archive)[backup.DB_NAME])],
    )
    with pytest.raises(backup.BackupError, match="isn't signed"):
        backup.restore_backup(unsigned, data_dir, env_key=KEY)
    assert (data_dir / backup.DB_NAME).read_bytes() == before

    # The untouched backup still restores.
    backup.restore_backup(archive, data_dir, env_key=KEY)


def test_signed_backup_with_a_trigger_is_refused(tmp_path: Path) -> None:
    """Defense in depth: even a correctly signed database may not bring its own triggers."""
    import hashlib

    data_dir = tmp_path / "data"
    _close(_app_with_secrets(data_dir))
    archive = _make_backup(data_dir, tmp_path / "out")
    work = tmp_path / "trigger.db"
    work.write_bytes(_read_entries(archive)[backup.DB_NAME])
    conn = sqlite3.connect(work)
    conn.execute(
        "CREATE TRIGGER keep_backdoor AFTER UPDATE OF revoked_at ON tokens "
        "BEGIN UPDATE tokens SET revoked_at = NULL; END"
    )
    conn.commit()
    conn.close()
    signed = tmp_path / "signed-trigger.tar.gz"
    _rewrite(archive, signed, db_bytes=work.read_bytes())
    assert hashlib.sha256(work.read_bytes()).hexdigest()
    target = _restore_dir(tmp_path)
    _assert_refused(signed, target, "trigger Act-CI doesn't make")


def test_backup_needs_a_master_key(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    with pytest.raises(backup.BackupError, match="No master key found"):
        _make_backup(source, tmp_path / "out", key=None)


def _tar_header_bomb(path: Path, kind: bytes, size: int) -> None:
    import gzip

    info = tarfile.TarInfo("././@LongLink" if kind == tarfile.GNUTYPE_LONGNAME else "././@PaxHeader")
    info.type = kind
    info.size = size
    header = info.tobuf(format=tarfile.USTAR_FORMAT if kind == tarfile.XHDTYPE else tarfile.GNU_FORMAT)
    zero = b"0" * (1024 * 1024)
    with gzip.open(path, "wb", compresslevel=1) as gz:
        gz.write(header)
        for _ in range(size // len(zero)):
            gz.write(zero)
        gz.write(b"\0" * 1024)


@pytest.mark.parametrize("kind", [tarfile.XHDTYPE, tarfile.GNUTYPE_LONGNAME])
def test_restore_memory_is_bounded_for_huge_tar_headers(tmp_path: Path, kind: bytes) -> None:
    """B3: tarfile reads pax and long-name headers into memory whole, before any name check."""
    import tracemalloc

    target = _restore_dir(tmp_path)
    bomb = tmp_path / "bomb.tar.gz"
    _tar_header_bomb(bomb, kind, 24 * 1024 * 1024)
    assert bomb.stat().st_size < 1024 * 1024
    tracemalloc.start()
    try:
        with pytest.raises(backup.BackupError):
            backup.restore_backup(bomb, target, env_key=None)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024, f"restore allocated {peak // (1024 * 1024)} MB"
    assert not (target / "act_ci.db").exists()


def test_deeply_nested_manifest_is_reported_not_crashing(tmp_path: Path) -> None:
    """B4: json.loads raises RecursionError, which used to escape as a traceback."""
    target = _restore_dir(tmp_path)
    archive = tmp_path / "deep.tar.gz"
    _write_entries(archive, [(backup.MANIFEST_NAME, b"[" * 60000)])
    _assert_refused(archive, target, "not valid JSON")


def test_download_dropped_before_the_body_still_cleans_up(tmp_path: Path) -> None:
    """B6: when the client is gone before the body starts, the body's generator never runs,
    so cleanup can't live only in its ``finally``."""
    import asyncio

    from act_ci import backup_routes

    data_dir = tmp_path / "data"
    _close(_app_with_secrets(data_dir))
    gate = backup.BackupGate()
    assert gate.try_start()
    work, archive, _ = backup.prepare_download(data_dir, env_key=KEY)
    response = backup_routes._BackupResponse(
        archive, backup_routes._Cleanup(work, gate), media_type="application/gzip"
    )

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(_message: dict[str, Any]) -> None:
        raise OSError("connection reset")

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}}
    with pytest.raises(Exception):
        asyncio.run(response(scope, receive, send))
    assert not work.exists()
    assert not gate.busy


def test_non_ascii_signature_fields_are_refused_not_crashing(
    tmp_path: Path, good_archive: Path
) -> None:
    """hmac.compare_digest raises TypeError on non-ASCII str; restore must refuse instead."""
    target = _restore_dir(tmp_path)
    bad_mac = tmp_path / "bad-mac.tar.gz"
    _rewrite(good_archive, bad_mac, manifest_changes={backup.MAC_FIELD: "é" * 64}, sign_key=None)
    _assert_refused(bad_mac, target, "signature")

    bad_fingerprint = tmp_path / "bad-fingerprint.tar.gz"
    _rewrite(
        good_archive,
        bad_fingerprint,
        manifest_changes={"master_key_fingerprint": "é" * 16},
        sign_key=None,
    )
    _assert_refused(bad_fingerprint, target, "master key|signature")

    bad_sum = tmp_path / "bad-sum.tar.gz"
    _rewrite(
        good_archive, bad_sum, manifest_changes={"database_sha256": "é" * 64}, fix_checksum=False
    )
    _assert_refused(bad_sum, target, "checksum")
