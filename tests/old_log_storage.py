"""Test helpers for step log storage before and after migration 15 (ACT-7)."""

from __future__ import annotations

from act_ci.db import Database

# Columns that hold step log text: run_steps.log_text up to 0.2.1, chunks since migration 15.
LOG_TEXT_COLUMNS = {("run_steps", "log_text"), ("run_step_log_chunks", "text")}


def store_logs_like_0_2_1(db: Database) -> None:
    """Put every step log back in ``run_steps.log_text``, as 0.2.1 stored them.

    Drops the chunk table and ``run_steps.log_chars``, and forgets migration 15, so opening
    the database again runs the upgrade on these logs.
    """
    with db.connection() as conn:
        run_ids = [r["id"] for r in conn.execute("SELECT id FROM runs").fetchall()]
    texts = [
        (step["log_text"], step["id"]) for run_id in run_ids for step in db.list_run_steps(run_id)
    ]
    with db.connection(write=True) as conn:
        conn.executemany("UPDATE run_steps SET log_text = ? WHERE id = ?", texts)
        conn.execute("DROP TABLE run_step_log_chunks")
        conn.execute("ALTER TABLE run_steps DROP COLUMN log_chars")
        conn.execute("DELETE FROM schema_migrations WHERE version = 15")
