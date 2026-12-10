"""Fixes from the security review of the admin API foundation (ACT-46): checks before any body
is read, a body size cap, error sanitising, the CSRF cookie, the runs index and route coverage."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from act_ci.admin_views import SIDEBAR_RUN_LIMIT
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.db import Database
from act_ci.security import CsrfSigner


# ---- The CSRF cookie ----


@pytest.mark.parametrize(
    "sid", ["0x" + "a" * 30, "-" + "a" * 31, "a_" * 16, "+" + "1" * 31, " " + "a" * 31,
            "a" * 31 + " ", "A" * 32, "a" * 31 + "\n", "a" * 33],
)
def test_only_lowercase_hex_session_ids_are_valid(sid: str) -> None:
    assert not CsrfSigner.is_valid_session_id(sid)


def test_new_session_ids_are_valid() -> None:
    assert CsrfSigner.is_valid_session_id(CsrfSigner.generate_session_id())
    assert CsrfSigner.is_valid_session_id("0123456789abcdef" * 2)


# ---- The newest runs come from an index ----


def _plan(db: Database, sql: str, params: tuple[Any, ...]) -> list[str]:
    with db.connection() as conn:
        return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]


_NEWEST = "ORDER BY created_at DESC, rowid DESC LIMIT ?"


@pytest.mark.parametrize(
    "sql,params",
    [
        # The sidebar (/admin/api/shell and the pages), and Needs you, which filters its runs.
        (f"SELECT repo_name, requested_ref, status, job_filter FROM runs {_NEWEST}",
         (SIDEBAR_RUN_LIMIT,)),
        # The runs list, all and by status.
        (f"SELECT * FROM runs {_NEWEST}", (500,)),
        (f"SELECT * FROM runs WHERE status = ? {_NEWEST}", ("failed", 500)),
    ],
)
def test_newest_runs_come_from_an_index_without_a_sort(app_instance, sql: str,
                                                        params: tuple[Any, ...]) -> None:
    plan = _plan(app_instance.state.db, sql, params)
    assert any("USING INDEX" in step for step in plan), plan
    assert not any("TEMP B-TREE" in step for step in plan), plan


def test_runs_of_one_repo_come_from_its_index(app_instance) -> None:
    # Sorted only among runs created in the same instant, which are few.
    plan = _plan(app_instance.state.db, f"SELECT * FROM runs WHERE repo_name = ? {_NEWEST}",
                 ("api", 500))
    assert plan[0].startswith("SEARCH runs USING INDEX idx_runs_repo_created"), plan
    assert "USE TEMP B-TREE FOR ORDER BY" not in plan, plan


def test_existing_databases_get_the_newest_runs_index(test_settings: Settings) -> None:
    create_app(test_settings)
    path = test_settings.data_dir / "act_ci.db"
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_runs_created")
    create_app(test_settings)
    with sqlite3.connect(path) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_runs_created" in names
