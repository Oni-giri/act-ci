"""A database upgraded from 0.2.1 must end up with the same schema as a new one.

Every feature branch adds its own migration and its own lines to SCHEMA_SQL. If one of
them is forgotten, new and upgraded installs drift apart; this test catches that.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from act_ci.db import Database

# SCHEMA_SQL exactly as released in 0.2.1 (db72beb), which recorded migrations 1 to 7.
SCHEMA_0_2_1 = Path(__file__).with_name("schema_0_2_1.sql")


def _make_0_2_1_database(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHEMA_0_2_1.read_text())
        # 0.2.1 created these two indexes in migrations 4 and 7, not in SCHEMA_SQL.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_runs_repo_group_status ON runs(repo_id, run_group, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_run_resources_reservation "
            "ON run_resources(reservation_active, slot_id)"
        )
        now = "2026-01-01T00:00:00.000000Z"
        conn.executemany(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            [(v, now) for v in range(1, 8)],
        )
        conn.execute(
            "INSERT INTO global_settings (id, git_credential_type, encrypted_git_credential, updated_at) "
            "VALUES (1, 'none', '', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO repos (name, git_url, default_image, created_at, updated_at) "
            "VALUES ('old-repo', 'https://git.example/old.git', 'img', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO runs (id, repo_id, repo_name, requested_ref, commit_sha, workflow_path, "
            "event_name, status, triggered_by, created_at, finished_at) "
            "VALUES ('run_old', 1, 'old-repo', 'main', ?, '.github/workflows/ci.yml', 'push', "
            "'passed', 'admin', ?, ?)",
            ("a" * 40, now, now),
        )
        conn.execute(
            "INSERT INTO run_steps (run_id, seq, job_id, job_name, step_id, step_name, status, log_text) "
            "VALUES ('run_old', 1, 'build', 'build', '1', 'Run tests', 'passed', 'hello')",
        )
        conn.commit()
    finally:
        conn.close()


def _schema(path: Path) -> dict[str, object]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        tables = sorted(
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        )
        columns = {
            table: {
                c["name"]: (c["type"].upper(), c["notnull"], c["dflt_value"], c["pk"])
                for c in conn.execute(f"PRAGMA table_info({table})")
            }
            for table in tables
        }
        indexes = sorted(
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
            )
        )
        versions = sorted(r[0] for r in conn.execute("SELECT version FROM schema_migrations"))
        return {"tables": tables, "columns": columns, "indexes": indexes, "versions": versions}
    finally:
        conn.close()


def test_upgraded_0_2_1_database_matches_a_new_one(tmp_path: Path) -> None:
    fresh_path = tmp_path / "fresh.db"
    old_path = tmp_path / "old.db"
    Database(fresh_path)
    _make_0_2_1_database(old_path)
    upgraded = Database(old_path)

    fresh = _schema(fresh_path)
    old = _schema(old_path)
    assert old["tables"] == fresh["tables"]
    for table in fresh["tables"]:
        assert old["columns"][table] == fresh["columns"][table], table
    assert old["indexes"] == fresh["indexes"]
    assert old["versions"] == fresh["versions"]

    # Data from 0.2.1 is still readable after the upgrade.
    run = upgraded.get_run("run_old")
    assert run is not None and run["status"] == "passed"
    assert [s["log_text"] for s in upgraded.list_run_steps("run_old")] == ["hello"]
    # Opening an upgraded database again changes nothing.
    Database(old_path)
    assert _schema(old_path) == old
