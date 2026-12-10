"""Step logs are stored in chunks, so a write costs the same however long the log is (ACT-7)."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import db as db_module
from act_ci import log_reads
from act_ci.db import LOG_CLEARED_PREFIX, STEP_LOG_TRUNCATION_MARKER, Database
from tests.old_log_storage import store_logs_like_0_2_1
from tests.test_log_reads import _add_run, _bearer, _log_requests


def _repo(db: Database) -> dict[str, Any]:
    if db.get_repo_by_name("app") is None:
        db.create_repo(
            name="app", git_url="https://github.com/example/app.git", credential_type="none",
            encrypted_credential="", default_image="img", timeout_seconds=60,
            encrypted_secrets="", secret_keys_json="[]",
        )
    return db.get_repo_by_name("app")


def _new_run(db: Database) -> str:
    repo = _repo(db)
    return db.create_run(
        repo_id=repo["id"], repo_name="app", requested_ref="main", workflow_path=None,
        event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]


def _append(db: Database, run_id: str, step_id: str, text: str, **kwargs: Any) -> None:
    db.upsert_step_log(
        run_id, job_id="build", job_name="Build", step_id=step_id, step_name=step_id,
        append_text=text, **kwargs,
    )


def _stored(db: Database) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    with db.connection() as conn:
        steps = conn.execute("SELECT id, log_text, log_chars FROM run_steps").fetchall()
        chunks = conn.execute(
            "SELECT step_row_id, chunk_no, text_chars, text FROM run_step_log_chunks "
            "ORDER BY step_row_id, chunk_no"
        ).fetchall()
    return steps, chunks


def _check_storage(db: Database) -> None:
    """Every chunk fits the chunk size, is numbered in order, and the lengths add up."""
    steps, chunks = _stored(db)
    by_step: dict[int, list[sqlite3.Row]] = {}
    for chunk in chunks:
        assert 0 < chunk["text_chars"] == len(chunk["text"]) <= db_module.LOG_CHUNK_CHARS
        by_step.setdefault(chunk["step_row_id"], []).append(chunk)
    for step in steps:
        assert step["log_text"] == ""
        own = by_step.get(step["id"], [])
        assert [c["chunk_no"] for c in own] == list(range(len(own)))
        assert step["log_chars"] == sum(c["text_chars"] for c in own)


def _iso_days_ago(days: int) -> str:
    ts = datetime.now(timezone.utc) - timedelta(days=days)
    return ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_appends_keep_order_limit_and_sizes_across_chunks(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db_module, "LOG_CHUNK_CHARS", 7)
    db = Database(tmp_path / "chunks.db")
    run_id = _new_run(db)
    pieces = ["", "a", "héllo ✓\n", "x" * 7, "😀" * 3, "", "line\r\n" * 4, "é" * 15]
    expected = ""
    for i, piece in enumerate(pieces):
        status = "passed" if i == len(pieces) - 1 else None
        _append(db, run_id, "s1", piece, status=status, max_log_chars=1000)
        expected += piece
    _append(db, run_id, "s2", "✓" * 30, max_log_chars=20)  # a new step, truncated at once
    _append(db, run_id, "s3", "ab" * 6, max_log_chars=20)
    _append(db, run_id, "s3", "cd" * 6, max_log_chars=20)  # crosses the limit
    _append(db, run_id, "s3", "dropped", max_log_chars=20)  # already over the limit

    steps = db.list_run_steps(run_id)
    assert [s["step_id"] for s in steps] == ["s1", "s2", "s3"]
    assert steps[0]["log_text"] == expected
    assert steps[0]["status"] == "passed"
    assert steps[1]["log_text"] == "✓" * 20 + STEP_LOG_TRUNCATION_MARKER
    assert steps[2]["log_text"] == "ab" * 6 + "cdcdcdcd" + STEP_LOG_TRUNCATION_MARKER
    total = sum(len(s["log_text"].encode("utf-8")) for s in steps)
    assert db.run_log_stats() == {"runs": 1, "bytes": total}
    _check_storage(db)
    assert len(_stored(db)[1]) > 10  # the logs really are split


def _wal_growth(db: Database, append: Any) -> int:
    wal = f"{db.db_path}-wal"
    before = os.path.getsize(wal)
    append()
    return os.path.getsize(wal) - before


def test_an_append_writes_the_same_amount_however_long_the_log(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "growth.db")
    real_connect = db._connect

    def connect_without_checkpoints() -> sqlite3.Connection:
        conn = real_connect()
        conn.execute("PRAGMA wal_autocheckpoint=0;")
        return conn

    monkeypatch.setattr(db, "_connect", connect_without_checkpoints)
    small, large = _new_run(db), _new_run(db)
    kib = "k" * 1023 + "\n"
    _append(db, small, "s1", kib)
    for _ in range(31):
        _append(db, large, "s1", kib * 62)  # about 1.9 MiB, under the 2 MiB limit

    holder = db._connect()  # keeps the WAL file: closing the last connection checkpoints it
    try:
        page_size = holder.execute("PRAGMA page_size").fetchone()[0]
        small_growth = _wal_growth(db, lambda: _append(db, small, "s1", kib))
        large_growth = _wal_growth(db, lambda: _append(db, large, "s1", kib))
    finally:
        holder.close()
    # Rewriting the whole 1.9 MiB log would add about 500 pages to the WAL.
    assert large_growth <= small_growth + 8 * page_size, (small_growth, large_growth)
    assert large_growth < 32 * page_size
    assert len(db.list_run_steps(large)[0]["log_text"]) == 31 * 62 * 1024 + 1024


def test_masking_covers_text_split_across_chunks(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db_module, "LOG_CHUNK_CHARS", 3)
    app = client.app
    secret = "supersecretvalue"
    # Failed, so the run page's report reads and masks it too.
    run_id = _add_run(app, log="a=supe", step_status="failed", secrets_dict={"ONE": secret})
    for piece in ("rsecr", "etvalue\n", f"b={secret}\n"):
        _append(app.state.service.db, run_id, "s1", piece)
    assert len(_stored(app.state.service.db)[1]) > 5
    monkeypatch.setattr(log_reads, "TEXT_PIECE_CHARS", 4)
    for name, request in _log_requests(run_id, _bearer(app)).items():
        body = client.request(**request).text
        assert "a=***" in body and "b=***" in body, name
        assert secret not in body, name


def test_upgrade_moves_existing_logs_into_chunks(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "upgrade.db")
    running = _new_run(db)
    _append(db, running, "s1", "héllo ✓\n" * 5000)  # bigger than a chunk
    _append(db, running, "s2", "")
    _append(db, running, "s3", "z" * 30, max_log_chars=20)  # truncated at the limit
    old = _new_run(db)
    _append(db, old, "s1", "old output\n")
    cleared = _new_run(db)
    _append(db, cleared, "s1", "cleared output\n")
    for run_id, days in ((old, 40), (cleared, 400)):
        db.finish_run(run_id, status="passed", exit_code=0)
        with db.connection(write=True) as conn:
            conn.execute(
                "UPDATE runs SET created_at = ?, finished_at = ? WHERE id = ?",
                (_iso_days_ago(days), _iso_days_ago(days), run_id),
            )
    first_marker = f"{LOG_CLEARED_PREFIX} first]\n"
    db.clear_run_logs_older_than(_iso_days_ago(300), first_marker)

    runs = (running, old, cleared)
    logs = {run_id: db.list_run_steps(run_id) for run_id in runs}
    stats = db.run_log_stats()
    assert logs[cleared][0]["log_text"] == first_marker

    store_logs_like_0_2_1(db)
    with db.connection() as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'run_step_log_chunks'"
        ).fetchone() is None
        old_text = conn.execute(
            "SELECT log_text FROM run_steps WHERE run_id = ? AND step_id = 's1'", (running,)
        ).fetchone()["log_text"]
    assert old_text == "héllo ✓\n" * 5000

    upgraded = Database(db.db_path)
    assert {run_id: upgraded.list_run_steps(run_id) for run_id in runs} == logs
    assert upgraded.run_log_stats() == stats
    _check_storage(upgraded)
    assert len(_stored(upgraded)[1]) > 3

    # Writes go on from where the old logs ended; the limit still counts the old text.
    _append(upgraded, running, "s1", "more\n")
    _append(upgraded, running, "s3", "dropped", max_log_chars=20)
    steps = upgraded.list_run_steps(running)
    assert steps[0]["log_text"] == "héllo ✓\n" * 5000 + "more\n"
    assert steps[2]["log_text"] == logs[running][2]["log_text"]

    # Clearing works on upgraded logs and leaves logs cleared earlier alone.
    upgraded.clear_run_logs_older_than(_iso_days_ago(30), f"{LOG_CLEARED_PREFIX} second]\n")
    assert upgraded.list_run_steps(old)[0]["log_text"] == f"{LOG_CLEARED_PREFIX} second]\n"
    assert upgraded.list_run_steps(cleared)[0]["log_text"] == first_marker
    _check_storage(upgraded)

    # Later starts change nothing.
    before = {run_id: upgraded.list_run_steps(run_id) for run_id in runs}
    again = Database(db.db_path)
    assert {run_id: again.list_run_steps(run_id) for run_id in runs} == before
    _check_storage(again)
