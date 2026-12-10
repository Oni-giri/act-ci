"""Level 1 tests for ACT-36: keep run artifacts, limit them, expire them and download them.

act's artifact server and a real ``actions/upload-artifact`` need Docker, so these tests write
the on-disk layout act v0.2.98 uses (see artifacts.py) themselves, or with a fake act.
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import gzip
import json
import os
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import artifacts as artifacts_mod
from act_ci.app import create_app
from act_ci.artifacts import (
    MIB,
    ArtifactStore,
    artifact_server_enabled,
    safe_download_name,
)
from act_ci.config import Settings, load_settings, validate_scheduler_settings
from act_ci.db import Database
from act_ci.models import TriggerRunRequest
from act_ci.runner import RunnerWorker
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture


def _settings(tmp_path: Path, **overrides) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        docker_binary="nonexistent-docker-cli",  # these tests never use Docker
        master_key_env="artifacts-test-master-key-minimum-32-bytes",
        csrf_secret_env="artifacts-test-csrf-secret-minimum-32-bytes",
        artifacts_max_mb=50,
        artifacts_run_max_mb=10,
        artifacts_days=7,
    )
    return dataclasses.replace(base, **overrides)


def _app(tmp_path: Path, **overrides):
    app = create_app(_settings(tmp_path, **overrides))
    svc = app.state.service
    svc.create_repo_admin(
        name="repo-a", git_url="https://github.com/example/repo-a.git", credential_type="none"
    )
    return app


def _run(app, *, private: bool = False) -> str:
    svc = app.state.service
    run = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="repo-a", ref="main", private=private)
    )
    svc.db.finish_run(run.id, status="failed", exit_code=1)
    return run.id


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _store(app) -> ArtifactStore:
    return app.state.service.artifact_store()


def _contents(store: ArtifactStore, run_id: str) -> dict[tuple[str, str], bytes]:
    out = {}
    for f in store.list_files(run_id):
        with store.open_file(f) as handle:
            out[(f.artifact, f.path)] = handle.read()
    return out


# ---- Copying act's layout ----


def test_keeps_v4_zips_and_v3_files_and_unpacks_gzipped_v3_files(tmp_path: Path) -> None:
    app = _app(tmp_path)
    run_id = _run(app)
    src = tmp_path / "act-artifacts"
    # upload-artifact v4: <run>/<name>/<name>.zip
    _write(src / "1" / "playwright-report" / "playwright-report.zip", b"PK\x03\x04zip-bytes")
    # upload-artifact v3: <run>/<name>/<path>, gzipped files end with .gz__
    _write(src / "1" / "screens" / "home.png", b"\x89PNG-home")
    _write(src / "1" / "screens" / "sub" / "trace.json.gz__", gzip.compress(b'{"trace": 1}'))

    store = _store(app)
    result = store.collect(run_id, src)

    assert result.files == 3 and not result.truncated
    assert _contents(store, run_id) == {
        ("playwright-report", "playwright-report.zip"): b"PK\x03\x04zip-bytes",
        ("screens", "home.png"): b"\x89PNG-home",
        ("screens", "sub/trace.json"): b'{"trace": 1}',
    }
    summary = store.run_summary(run_id)
    assert summary is not None
    assert summary["total_bytes"] == sum(len(v) for v in _contents(store, run_id).values())
    assert summary["truncated"] == 0
    assert summary["expires_at"] is not None
    # Stored under numbered names only: nothing a job named becomes a path on disk.
    assert sorted(p.name for p in (store.root / run_id).iterdir()) == ["0", "1", "2"]


def test_skips_symlinks_special_files_and_unsafe_names(tmp_path: Path) -> None:
    app = _app(tmp_path)
    run_id = _run(app)
    secret = _write(tmp_path / "outside" / "master.key", b"TOP-SECRET")
    src = tmp_path / "act-artifacts"
    _write(src / "1" / "art" / "ok.txt", b"fine")
    (src / "1" / "art" / "link.txt").symlink_to(secret)
    (src / "1" / "art" / "linked-dir").symlink_to(secret.parent, target_is_directory=True)
    (src / "1" / "linked-artifact").symlink_to(secret.parent, target_is_directory=True)
    os.mkfifo(src / "1" / "art" / "pipe")
    _write(src / "1" / "art" / "bad\x01name.txt", b"control character")
    _write(src / "1" / "art" / "back\\slash.txt", b"backslash")

    store = _store(app)
    result = store.collect(run_id, src)

    assert _contents(store, run_id) == {("art", "ok.txt"): b"fine"}
    assert result.skipped == 6
    assert "Skipped 6" in result.summary()
    assert all(b"TOP-SECRET" not in v for v in _contents(store, run_id).values())


def test_open_file_refuses_a_stored_file_replaced_by_a_symlink(tmp_path: Path) -> None:
    app = _app(tmp_path)
    run_id = _run(app)
    src = tmp_path / "act-artifacts"
    _write(src / "1" / "art" / "a.txt", b"a")
    store = _store(app)
    store.collect(run_id, src)
    kept = store.list_files(run_id)[0]
    stored = store.root / run_id / kept.stored_name
    stored.unlink()
    stored.symlink_to(_write(tmp_path / "outside.txt", b"outside"))
    with pytest.raises(OSError):
        store.open_file(kept)
    kept.stored_name = "../../act_ci.db"
    with pytest.raises(FileNotFoundError):
        store.open_file(kept)


# ---- Limits ----


def test_per_run_limit_counts_bytes_while_copying_and_drops_the_file_that_does_not_fit(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path, artifacts_run_max_mb=1)
    run_id = _run(app)
    src = tmp_path / "act-artifacts"
    _write(src / "1" / "a" / "first.bin", b"x" * (600 * 1024))
    _write(src / "1" / "b" / "second.bin", b"y" * (600 * 1024))
    _write(src / "1" / "c" / "third.bin", b"z" * 10)

    store = _store(app)
    result = store.collect(run_id, src)

    assert result.truncated
    assert "per run" in result.summary()
    assert [(f.artifact, f.path) for f in store.list_files(run_id)] == [("a", "first.bin")]
    on_disk = sum(p.stat().st_size for p in (store.root / run_id).iterdir())
    assert on_disk == 600 * 1024  # the half-copied second file was deleted
    summary = store.run_summary(run_id)
    assert summary is not None and summary["truncated"] == 1
    assert "ACT_CI_ARTIFACTS_RUN_MAX_MB" in summary["note"]


def test_a_small_gzip_that_unpacks_past_the_limit_is_stopped(tmp_path: Path) -> None:
    app = _app(tmp_path, artifacts_run_max_mb=1)
    run_id = _run(app)
    src = tmp_path / "act-artifacts"
    bomb = gzip.compress(b"\0" * (20 * MIB))
    assert len(bomb) < 100 * 1024
    _write(src / "1" / "art" / "bomb.bin.gz__", bomb)

    store = _store(app)
    result = store.collect(run_id, src)

    assert result.truncated and result.files == 0
    assert store.list_files(run_id) == []
    assert sum(p.stat().st_size for p in (store.root / run_id).iterdir()) == 0


def test_file_count_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artifacts_mod, "MAX_FILES_PER_RUN", 3)
    app = _app(tmp_path)
    run_id = _run(app)
    src = tmp_path / "act-artifacts"
    for i in range(5):
        _write(src / "1" / "many" / f"f{i}.txt", b"1")
    result = _store(app).collect(run_id, src)
    assert result.truncated and result.files == 3
    assert "3 files" in result.summary()


def test_total_limit_deletes_the_oldest_runs_artifacts_first(tmp_path: Path) -> None:
    app = _app(tmp_path, artifacts_max_mb=2, artifacts_run_max_mb=1)
    store = _store(app)
    runs = []
    for i in range(3):
        run_id = _run(app)
        src = tmp_path / f"act-{i}"
        _write(src / "1" / "art" / "data.bin", bytes([i]) * (900 * 1024))
        result = store.collect(run_id, src)
        assert result.files == 1 and not result.truncated
        runs.append((run_id, result))

    assert store.total_bytes() <= 2 * MIB
    assert store.list_files(runs[0][0]) == []  # oldest went first
    assert not (store.root / runs[0][0]).exists()
    assert len(store.list_files(runs[1][0])) == 1
    assert len(store.list_files(runs[2][0])) == 1
    assert runs[2][1].evicted_runs == [runs[0][0]]
    assert "older run" in runs[2][1].summary()


def test_per_run_limit_is_never_more_than_the_total_limit(tmp_path: Path) -> None:
    app = _app(tmp_path, artifacts_max_mb=1, artifacts_run_max_mb=100)
    store = _store(app)
    assert store.run_max_bytes == MIB
    run_id = _run(app)
    src = tmp_path / "act"
    _write(src / "1" / "art" / "big.bin", b"b" * (2 * MIB))
    result = store.collect(run_id, src)
    assert result.truncated and store.total_bytes() == 0


def test_full_disk_stops_copying_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path)
    run_id = _run(app)
    src = tmp_path / "act"
    _write(src / "1" / "a" / "first.txt", b"first")
    _write(src / "1" / "b" / "second.txt", b"second")
    real_open = open

    class FullDisk:
        def __init__(self, handle):
            self.handle = handle

        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        def flush(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

    def fake_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if mode == "xb" and Path(path).name == "1":
            return FullDisk(handle)
        return handle

    monkeypatch.setattr("builtins.open", fake_open)
    store = _store(app)
    result = store.collect(run_id, src)
    monkeypatch.undo()

    assert result.truncated
    assert "disk is full" in result.summary()
    assert [(f.artifact, f.path) for f in store.list_files(run_id)] == [("a", "first.txt")]
    assert not (store.root / run_id / "1").exists()


def test_nothing_is_kept_when_keeping_is_off(tmp_path: Path) -> None:
    app = _app(tmp_path, artifacts_max_mb=0)
    run_id = _run(app)
    src = tmp_path / "act"
    _write(src / "1" / "art" / "a.txt", b"a")
    store = _store(app)
    assert not store.enabled
    assert store.collect(run_id, src).files == 0
    assert not store.root.exists()


# ---- Deleting ----


def test_clean_deletes_expired_and_orphaned_artifacts(tmp_path: Path) -> None:
    app = _app(tmp_path, artifacts_days=7)
    store = _store(app)
    old_run, new_run = _run(app), _run(app)
    for run_id in (old_run, new_run):
        src = tmp_path / f"act-{run_id}"
        _write(src / "1" / "art" / "a.txt", b"a")
        store.collect(run_id, src)
    with app.state.db.connection(write=True) as conn:
        conn.execute(
            "UPDATE run_artifact_sets SET kept_at = ? WHERE run_id = ?",
            ((datetime.now(timezone.utc) - timedelta(days=8)).isoformat(), old_run),
        )
    _write(store.root / "run_gone" / "0", b"left behind")

    stats = store.clean()

    assert stats["expired"] == 1 and stats["orphans"] == 1
    assert store.list_files(old_run) == [] and not (store.root / old_run).exists()
    assert len(store.list_files(new_run)) == 1
    assert not (store.root / "run_gone").exists()
    # Days 0: never expire.
    keep_forever = ArtifactStore(
        store.root, app.state.db, total_max_bytes=50 * MIB, run_max_bytes=MIB, keep_days=0
    )
    assert keep_forever.clean(datetime.now(timezone.utc) + timedelta(days=999))["expired"] == 0


def test_clean_enforces_a_lowered_total_limit(tmp_path: Path) -> None:
    app = _app(tmp_path, artifacts_max_mb=10, artifacts_run_max_mb=1)
    store = _store(app)
    ids = []
    for i in range(3):
        run_id = _run(app)
        src = tmp_path / f"act-{i}"
        _write(src / "1" / "art" / "a.bin", b"a" * (700 * 1024))
        store.collect(run_id, src)
        ids.append(run_id)
    store.total_max_bytes = MIB
    assert store.clean()["over_limit"] == 2
    assert [len(store.list_files(r)) for r in ids] == [0, 0, 1]


def test_artifacts_are_deleted_with_their_repository(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc = app.state.service
    run_id = _run(app)
    src = tmp_path / "act"
    _write(src / "1" / "art" / "a.txt", b"a")
    store = _store(app)
    store.collect(run_id, src)
    assert (store.root / run_id).is_dir()

    repo_id = svc.db.get_repo_by_name("repo-a")["id"]
    assert svc.delete_repo_admin(repo_id)

    assert not (store.root / run_id).exists()
    with svc.db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_artifacts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM run_artifact_sets").fetchone()[0] == 0


def test_a_run_deleted_while_copying_leaves_no_files(tmp_path: Path) -> None:
    app = _app(tmp_path)
    src = tmp_path / "act"
    _write(src / "1" / "art" / "a.txt", b"a")
    store = _store(app)
    with pytest.raises(LookupError):
        store.collect("run_00000000deadbeef", src)
    assert not (store.root / "run_00000000deadbeef").exists()


# ---- Downloads: API, UI and MCP ----


def _kept_run(app, tmp_path: Path, *, private: bool = False) -> str:
    run_id = _run(app, private=private)
    src = tmp_path / f"act-{run_id}"
    _write(src / "1" / "report" / "index.html", b"<script>alert(1)</script>")
    _write(src / "1" / "trace" / "trace.zip", b"PK\x03\x04trace")
    _store(app).collect(run_id, src)
    return run_id


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_api_lists_and_downloads_artifacts_as_attachments(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc = app.state.service
    _, op = svc.create_token(name="op", role="operator")
    run_id = _kept_run(app, tmp_path)
    other_run = _kept_run(app, tmp_path)
    with TestClient(app) as client:
        listing = client.get(f"/api/v1/runs/{run_id}/artifacts", headers=_headers(op))
        assert listing.status_code == 200
        body = listing.json()
        assert body["keeping_enabled"] is True and body["truncated"] is False
        files = {(f["artifact"], f["path"]): f for f in body["files"]}
        html = files[("report", "index.html")]
        assert html["download_url"] == f"/api/v1/runs/{run_id}/artifacts/{html['id']}"

        resp = client.get(html["download_url"], headers=_headers(op))
        assert resp.status_code == 200
        assert resp.content == b"<script>alert(1)</script>"
        assert resp.headers["content-type"] == "application/octet-stream"
        assert resp.headers["content-disposition"] == 'attachment; filename="index.html"'
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in resp.headers["content-security-policy"]
        assert resp.headers["content-length"] == str(len(resp.content))

        # A file id from another run isn't served under this run.
        other_id = client.get(
            f"/api/v1/runs/{other_run}/artifacts", headers=_headers(op)
        ).json()["files"][0]["id"]
        assert client.get(
            f"/api/v1/runs/{run_id}/artifacts/{other_id}", headers=_headers(op)
        ).status_code == 404
        assert client.get(f"/api/v1/runs/{run_id}/artifacts/{html['id']}").status_code == 401
        assert client.get(
            f"/api/v1/runs/{run_id}/artifacts/not-a-number", headers=_headers(op)
        ).status_code == 422


def test_viewers_cannot_list_or_download_private_run_artifacts(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc = app.state.service
    _, viewer = svc.create_token(name="viewer", role="viewer")
    _, op = svc.create_token(name="op", role="operator")
    public = _kept_run(app, tmp_path)
    private = _kept_run(app, tmp_path, private=True)
    with TestClient(app) as client:
        pub = client.get(f"/api/v1/runs/{public}/artifacts", headers=_headers(viewer))
        assert pub.status_code == 200 and len(pub.json()["files"]) == 2
        assert pub.json()["download_allowed"] is False
        url = pub.json()["files"][0]["download_url"]
        # Logs are masked but artifacts can't be: viewers list them, but don't download them.
        denied = client.get(url, headers=_headers(viewer))
        assert denied.status_code == 403
        assert "ACT_CI_ARTIFACTS_VIEWER_DOWNLOAD" in denied.text
        assert client.get(url, headers=_headers(op)).status_code == 200

        assert client.get(
            f"/api/v1/runs/{private}/artifacts", headers=_headers(viewer)
        ).status_code == 403
        priv_files = client.get(
            f"/api/v1/runs/{private}/artifacts", headers=_headers(op)
        ).json()["files"]
        for f in priv_files:
            assert client.get(f["download_url"], headers=_headers(viewer)).status_code == 403
            assert client.get(f["download_url"], headers=_headers(op)).status_code == 200


def test_mcp_lists_artifacts_with_download_urls_but_no_file_contents(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc = app.state.service
    _, op = svc.create_token(name="op", role="operator")
    run_id = _kept_run(app, tmp_path)
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            headers=_headers(op),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_run_artifacts", "arguments": {"run_id": run_id}},
            },
        )
        result = resp.json()["result"]
        assert result["isError"] is False
        files = result["structuredContent"]["files"]
        assert {f["path"] for f in files} == {"index.html", "trace.zip"}
        assert all(f["download_url"].startswith(f"/api/v1/runs/{run_id}/artifacts/") for f in files)
        assert "alert(1)" not in resp.text
        missing = client.post(
            "/mcp",
            headers=_headers(op),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_run_artifacts", "arguments": {}},
            },
        )
        assert missing.json()["error"]["code"] == -32602


def test_run_report_lists_artifacts_and_the_admin_downloads_them(tmp_path: Path) -> None:
    app = _app(tmp_path, artifacts_run_max_mb=1)
    run_id = _run(app)
    src = tmp_path / "act"
    _write(src / "1" / "<b>x" / "page.html", b"<h1>hi</h1>")
    _write(src / "1" / "big" / "big.bin", b"x" * (2 * MIB))
    _store(app).collect(run_id, src)
    with TestClient(app) as client:
        report = client.get(f"/admin/api/runs/{run_id}/report")
        assert report.status_code == 200
        listing = report.json()["artifacts"]
        assert listing["keeping_enabled"] is True
        # The name as JSON text: the app shows it as text, never as HTML.
        assert [(f["artifact"], f["path"]) for f in listing["files"]] == [("<b>x", "page.html")]
        assert listing["truncated"] is True  # "Some artifacts weren't kept"
        file_id = _store(app).list_files(run_id)[0].id
        assert listing["files"][0]["download_url"] == f"/runs/{run_id}/artifacts/{file_id}"

        resp = client.get(f"/runs/{run_id}/artifacts/{file_id}")
        assert resp.status_code == 200
        assert resp.content == b"<h1>hi</h1>"
        assert resp.headers["content-type"] == "application/octet-stream"
        assert resp.headers["content-disposition"].startswith("attachment;")
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert client.get(f"/runs/{run_id}/artifacts/999999").status_code == 404
        # Bearer tokens can't use the admin download.
        _, op = app.state.service.create_token(name="op", role="operator")
        assert client.get(
            f"/runs/{run_id}/artifacts/{file_id}", headers=_headers(op)
        ).status_code == 403


def test_run_report_without_artifacts_lists_no_files(tmp_path: Path) -> None:
    app = _app(tmp_path)
    run_id = _run(app)
    with TestClient(app) as client:
        listing = client.get(f"/admin/api/runs/{run_id}/report").json()["artifacts"]
        assert listing["files"] == [] and listing["truncated"] is False


def test_safe_download_name() -> None:
    assert safe_download_name("dir/report.html") == "report.html"
    assert safe_download_name('evil"; filename=x.html') == "evil_filename_x.html"
    assert safe_download_name("..") == "artifact"
    assert safe_download_name("é漢字.zip") == "zip"
    assert safe_download_name("a\r\nb.txt") == "a_b.txt"


# ---- Settings, the runner and the database ----


def test_settings_defaults_and_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("ACT_CI_ARTIFACTS_MAX_MB", "ACT_CI_ARTIFACTS_RUN_MAX_MB", "ACT_CI_ARTIFACTS_DAYS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("ACT_CI_ARTIFACT_SERVER", raising=False)
    settings = load_settings()
    assert (settings.artifacts_max_mb, settings.artifacts_run_max_mb, settings.artifacts_days) == (
        0,
        100,
        7,
    )
    assert artifact_server_enabled(settings) is False
    monkeypatch.setenv("ACT_CI_ARTIFACTS_MAX_MB", "2048")
    monkeypatch.setenv("ACT_CI_ARTIFACTS_RUN_MAX_MB", "50")
    monkeypatch.setenv("ACT_CI_ARTIFACTS_DAYS", "3")
    settings = load_settings()
    assert (settings.artifacts_max_mb, settings.artifacts_run_max_mb, settings.artifacts_days) == (
        2048,
        50,
        3,
    )
    assert artifact_server_enabled(settings) is True
    monkeypatch.setenv("ACT_CI_ARTIFACT_SERVER", "1")
    assert artifact_server_enabled(dataclasses.replace(settings, artifacts_max_mb=0)) is True
    for bad in (
        {"artifacts_max_mb": -1},
        {"artifacts_run_max_mb": 0},
        {"artifacts_days": -1},
    ):
        with pytest.raises(RuntimeError):
            validate_scheduler_settings(dataclasses.replace(settings, **bad))


def test_migration_17_adds_the_artifact_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "act_ci.db"
    Database(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE run_artifacts")
    conn.execute("DROP TABLE run_artifact_sets")
    conn.execute("DELETE FROM schema_migrations WHERE version = 17")
    conn.commit()
    conn.close()
    db = Database(db_path)
    with db.connection() as c:
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        versions = {r["version"] for r in c.execute("SELECT version FROM schema_migrations")}
    assert {"run_artifacts", "run_artifact_sets"} <= tables
    assert 17 in versions


def _fake_act(tmp_path: Path, exit_code: int, *, sleep: float = 0) -> Path:
    """A fake act that uploads like act's artifact server would, then ends with exit_code."""
    script = tmp_path / "fake_act.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import gzip, json, os, sys\n"
        "args = sys.argv[1:]\n"
        "if '-C' not in args:\n"
        "    sys.exit(0)\n"
        "base = args[args.index('--artifact-server-path') + 1]\n"
        "os.makedirs(os.path.join(base, '1', 'report'), exist_ok=True)\n"
        "open(os.path.join(base, '1', 'report', 'report.zip'), 'wb').write(b'PK-report')\n"
        "os.makedirs(os.path.join(base, '1', 'logs'), exist_ok=True)\n"
        "open(os.path.join(base, '1', 'logs', 'out.txt.gz__'), 'wb').write(gzip.compress(b'log'))\n"
        "print(json.dumps({'jobID':'test','job':'Test','stepID':'s1','step':'Upload',"
        f"'stage':'Main','executionResult':{'success' if exit_code == 0 else 'failure'!r},"
        "'msg':'uploaded'}), flush=True)\n"
        f"import time; time.sleep({sleep})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    script.chmod(os.stat(script).st_mode | stat.S_IEXEC)
    return script


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code,status", [(0, "passed"), (1, "failed")])
async def test_runner_keeps_artifacts_when_the_run_ends(
    tmp_path: Path, exit_code: int, status: str
) -> None:
    repo_dir = tmp_path / "fixture-repo"
    sha = init_local_git_fixture(repo_dir)
    app = create_app(
        _settings(tmp_path, act_binary=str(_fake_act(tmp_path, exit_code)), enable_worker=True)
    )
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    svc.create_repo_admin(name="local", git_url=str(repo_dir))

    await worker.start()
    try:
        run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local", ref=sha))
        for _ in range(200):
            if svc.get_run_status(ADMIN_PRINCIPAL, run.id).status not in ("queued", "running"):
                break
            await asyncio.sleep(0.05)
        final = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    finally:
        await worker.stop()

    assert final.status == status
    listing = svc.list_run_artifacts(ADMIN_PRINCIPAL, run.id)
    assert {(f.artifact, f.path, f.size_bytes) for f in listing.files} == {
        ("report", "report.zip", 9),
        ("logs", "out.txt", 3),
    }
    _, handle = svc.open_run_artifact(ADMIN_PRINCIPAL, run.id, listing.files[0].id)
    with handle:
        assert handle.read() in (b"PK-report", b"log")
    logs = svc.get_run_logs(ADMIN_PRINCIPAL, run.id)
    assert "Kept 2 artifact files" in logs.raw_log
    # The run's temporary folder, where act wrote them, is gone.
    assert not list((tmp_path / "data" / "slots" / "slot-0" / "tmp").glob("tmp-*"))


@pytest.mark.asyncio
async def test_runner_keeps_artifacts_of_a_cancelled_run(tmp_path: Path) -> None:
    repo_dir = tmp_path / "fixture-repo"
    sha = init_local_git_fixture(repo_dir)
    app = create_app(
        _settings(tmp_path, act_binary=str(_fake_act(tmp_path, 0, sleep=60)), enable_worker=True)
    )
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    svc.create_repo_admin(name="local", git_url=str(repo_dir))

    await worker.start()
    try:
        run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local", ref=sha))
        for _ in range(200):  # wait until the fake act has uploaded
            logs = svc.get_run_logs(ADMIN_PRINCIPAL, run.id)
            if "uploaded" in logs.raw_log:
                break
            await asyncio.sleep(0.05)
        svc.cancel_run(ADMIN_PRINCIPAL, run.id)
        for _ in range(200):
            if svc.get_run_status(ADMIN_PRINCIPAL, run.id).status not in ("queued", "running"):
                break
            await asyncio.sleep(0.05)
        final = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    finally:
        await worker.stop()
    assert final.status == "cancelled"
    assert len(svc.list_run_artifacts(ADMIN_PRINCIPAL, run.id).files) == 2


@pytest.mark.asyncio
async def test_a_failure_while_keeping_artifacts_does_not_change_the_run_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = tmp_path / "fixture-repo"
    sha = init_local_git_fixture(repo_dir)
    app = create_app(
        _settings(tmp_path, act_binary=str(_fake_act(tmp_path, 0)), enable_worker=True)
    )
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    svc.create_repo_admin(name="local", git_url=str(repo_dir))

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(worker.artifacts, "collect", broken)
    await worker.start()
    try:
        run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local", ref=sha))
        for _ in range(200):
            if svc.get_run_status(ADMIN_PRINCIPAL, run.id).status not in ("queued", "running"):
                break
            await asyncio.sleep(0.05)
        final = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    finally:
        await worker.stop()
    assert final.status == "passed"
    assert "Couldn't keep this run's artifacts" in svc.get_run_logs(ADMIN_PRINCIPAL, run.id).raw_log


def test_act_gets_the_artifact_server_when_artifacts_are_kept(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    worker: RunnerWorker = app.state.worker
    assert artifact_server_enabled(worker.settings)
    off = create_app(_settings(tmp_path / "off", artifacts_max_mb=0))
    assert not artifact_server_enabled(off.state.worker.settings)
    cmd = worker.build_act_command(
        default_image="img",
        event_name=None,
        workflow_arg=None,
        workspace_dir=tmp_path,
        secret_file=tmp_path / "s",
        artifact_dir=tmp_path / "art",
    )
    assert cmd[cmd.index("--artifact-server-path") + 1] == str(tmp_path / "art")


def test_viewers_download_artifacts_only_when_the_server_allows_it(tmp_path: Path) -> None:
    """Review 4 A5: ACT_CI_ARTIFACTS_VIEWER_DOWNLOAD=1 lets viewers download public runs'
    artifacts; private runs stay closed to them."""
    app = _app(tmp_path, artifacts_viewer_download=True)
    svc = app.state.service
    _, viewer = svc.create_token(name="viewer", role="viewer")
    public = _kept_run(app, tmp_path)
    with TestClient(app) as client:
        listed = client.get(f"/api/v1/runs/{public}/artifacts", headers=_headers(viewer)).json()
        assert listed["download_allowed"] is True
        assert client.get(listed["files"][0]["download_url"], headers=_headers(viewer)).status_code == 200
    denied = [e for e in app.state.db.list_audit_logs() if e["result"] == "denied:viewer"]
    assert denied == []


def test_viewer_download_setting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ACT_CI_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ACT_CI_ARTIFACTS_VIEWER_DOWNLOAD", raising=False)
    assert load_settings().artifacts_viewer_download is False
    monkeypatch.setenv("ACT_CI_ARTIFACTS_VIEWER_DOWNLOAD", "1")
    assert load_settings().artifacts_viewer_download is True


def test_collect_stops_walking_a_folder_with_too_many_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 4 A9: every file act's folder holds used to be listed in memory first."""
    monkeypatch.setattr(artifacts_mod, "MAX_SCANNED_ENTRIES", 50)
    monkeypatch.setattr(artifacts_mod, "MAX_FILES_PER_RUN", 20)
    app = _app(tmp_path)
    run_id = _run(app)
    source = tmp_path / "act-artifacts"
    for i in range(200):
        _write(source / "1" / "many" / f"f{i:04d}.txt", b"x")
    seen: list[int] = []
    real = artifacts_mod._find_uploads

    def counting(*args, **kwargs):
        for upload in real(*args, **kwargs):
            seen.append(1)
            yield upload

    monkeypatch.setattr(artifacts_mod, "_find_uploads", counting)
    result = _store(app).collect(run_id, source)
    assert result.truncated
    assert len(seen) <= 21  # stops one past what can be kept
    assert result.files == 20
    assert any("Stopped looking after 50" in n for n in result.notes) or any(
        "20 files" in n for n in result.notes
    )

    # A folder with more entries than are looked at says so.
    run2 = _run(app)
    monkeypatch.setattr(artifacts_mod, "MAX_FILES_PER_RUN", 2000)
    result = _store(app).collect(run2, source)
    assert result.truncated and result.files <= 50
    assert any("Stopped looking after 50 files and folders" in n for n in result.notes)


def test_folder_use_counts_bytes_and_stops_early(tmp_path: Path) -> None:
    for i in range(30):
        _write(tmp_path / "a" / f"{i}", b"12345")
    use = artifacts_mod.folder_use(tmp_path)
    assert use.bytes == 150 and not use.too_many
    assert artifacts_mod.folder_use(tmp_path, max_entries=10).too_many
