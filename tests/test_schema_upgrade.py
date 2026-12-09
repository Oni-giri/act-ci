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


# ---- From 0.3.0 (schema 15) through the migrations of ACT-35 to ACT-41 ----

# The schema 0.3.0 (0f6dfed) creates, taken from its sqlite_master: migrations 1-12, 14, 15.
SCHEMA_0_3_0 = Path(__file__).with_name("schema_0_3_0.sql")
VERSIONS_0_3_0 = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 15]
NEW_VERSIONS = [17, 18, 20, 22]


def _make_0_3_0_database(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHEMA_0_3_0.read_text())
        now = "2026-06-01T00:00:00.000000Z"
        conn.executemany(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            [(v, now) for v in VERSIONS_0_3_0],
        )
        conn.execute(
            "INSERT INTO global_settings (id, git_credential_type, encrypted_git_credential, "
            "updated_at) VALUES (1, 'none', '', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO repos (name, git_url, default_image, created_at, updated_at) "
            "VALUES ('old-repo', 'https://git.example/old.git', 'img', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO runs (id, repo_id, repo_name, requested_ref, commit_sha, workflow_path, "
            "event_name, status, triggered_by, created_at, finished_at, job_filter) "
            "VALUES ('run_old', 1, 'old-repo', 'main', ?, '.github/workflows/ci.yml', 'push', "
            "'failed', 'admin', ?, ?, NULL)",
            ("a" * 40, now, now),
        )
        conn.execute(
            "INSERT INTO run_steps (run_id, seq, job_id, job_name, step_id, step_name, status, "
            "exit_code) VALUES ('run_old', 1, 'test', 'test', '1', 'Run tests', 'failed', 1)",
        )
        conn.commit()
    finally:
        conn.close()


def _column_order(path: Path) -> dict[str, list[str]]:
    conn = sqlite3.connect(str(path))
    try:
        return {
            table: [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]
            for table in ("runs", "repos")
        }
    finally:
        conn.close()


def test_upgraded_0_3_0_database_matches_a_new_one(tmp_path: Path) -> None:
    fresh_path = tmp_path / "fresh.db"
    old_path = tmp_path / "old.db"
    Database(fresh_path)
    _make_0_3_0_database(old_path)
    assert _schema(old_path)["versions"] == VERSIONS_0_3_0
    upgraded = Database(old_path)

    fresh = _schema(fresh_path)
    old = _schema(old_path)
    assert fresh["versions"] == VERSIONS_0_3_0 + NEW_VERSIONS
    assert old["versions"] == fresh["versions"]
    assert old["tables"] == fresh["tables"]
    assert {"run_schedules", "run_artifacts", "run_artifact_sets"} <= set(fresh["tables"])  # type: ignore[arg-type]
    for table in fresh["tables"]:  # type: ignore[union-attr]
        assert old["columns"][table] == fresh["columns"][table], table  # type: ignore[index]
    assert old["indexes"] == fresh["indexes"]
    assert "idx_runs_rerun_of" in fresh["indexes"]  # type: ignore[operator]
    # Columns the migrations add end up where SCHEMA_SQL puts them.
    assert _column_order(old_path) == _column_order(fresh_path)

    # 0.3.0 data still reads, with the new columns' defaults.
    run = upgraded.get_run("run_old")
    assert run is not None and run["status"] == "failed"
    assert run["rerun_of_run_id"] is None and run["schedule_id"] is None
    assert upgraded.get_repo_by_name("old-repo")["runner_build"] == "off"  # type: ignore[index]
    assert upgraded.failed_job_ids("run_old") == ["test"]
    # Opening an upgraded database again changes nothing.
    Database(old_path)
    assert _schema(old_path) == old


def test_each_new_migration_runs_on_its_own(tmp_path: Path) -> None:
    """A database that already has some of the new migrations (for example from a build of one
    feature branch) gets only the missing ones, each checked by its own version."""
    path = tmp_path / "partly.db"
    _make_0_3_0_database(path)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("ALTER TABLE runs ADD COLUMN schedule_id INTEGER")
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (20, 'earlier')"
        )
        conn.commit()
    finally:
        conn.close()
    Database(path)
    fresh_path = tmp_path / "fresh.db"
    Database(fresh_path)
    upgraded, fresh = _schema(path), _schema(fresh_path)
    assert upgraded["versions"] == fresh["versions"]
    for table in fresh["tables"]:  # type: ignore[union-attr]
        assert upgraded["columns"][table] == fresh["columns"][table], table  # type: ignore[index]
    assert upgraded["indexes"] == fresh["indexes"]
    conn = sqlite3.connect(str(path))
    try:
        applied = dict(conn.execute("SELECT version, applied_at FROM schema_migrations"))
    finally:
        conn.close()
    assert applied[20] == "earlier"  # not run again
