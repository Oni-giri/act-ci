"""Fixes from the security review of the admin API foundation (ACT-46): checks before any body
is read, a body size cap, error sanitising, the CSRF cookie, the runs index and route coverage."""

from __future__ import annotations

import sqlite3
from typing import Any, get_args

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from starlette.responses import PlainTextResponse
from starlette.routing import BaseRoute, Mount, Route

from act_ci.admin_api import ADMIN_API_PREFIX, is_admin_api_path
from act_ci.admin_api_models import StepStatus
from act_ci.admin_api_schema import admin_openapi
from act_ci.admin_views import SIDEBAR_RUN_LIMIT
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.db import VALID_RUN_STATUSES, Database
from act_ci.security import CsrfSigner
from act_ci.service import job_status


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


# ---- Statuses in the generated types, and no route that skips the checks ----


def _enum(schemas: dict[str, Any], model: str, field: str = "status") -> list[str]:
    return sorted(schemas[model]["properties"][field]["enum"])


def test_statuses_are_literal_unions_in_the_schema() -> None:
    schemas = admin_openapi()["components"]["schemas"]
    run_statuses = sorted(VALID_RUN_STATUSES)
    assert _enum(schemas, "AdminRun") == run_statuses
    assert _enum(schemas, "AdminStepLogs") == run_statuses
    step_statuses = ["cancelled", "failed", "passed", "running", "skipped"]
    assert _enum(schemas, "AdminRunStep") == step_statuses
    assert _enum(schemas, "AdminRunJob") == step_statuses


def test_job_statuses_are_step_statuses() -> None:
    for steps in ([], ["running"], ["failed"], ["cancelled"], ["skipped"], ["passed"]):
        assert job_status(steps) in get_args(StepStatus)


def _not_fastapi_routes(app: FastAPI) -> list[str]:
    """Routes that could answer under /admin/api without the router's checks: a plain Starlette
    ``Route``, or a ``Mount`` whose path covers /admin/api or is inside it."""
    found = []
    for ctx in iter_route_contexts(app.routes):
        route = ctx.original_route
        if isinstance(route, APIRoute) or not isinstance(route, (Route, Mount)):
            continue
        path = ctx.path or ""
        under = is_admin_api_path(path)
        covers = isinstance(route, Mount) and (path == "" or is_admin_api_path(path)
                                               or ADMIN_API_PREFIX.startswith(path + "/"))
        if under or covers:
            found.append(f"{type(route).__name__} {path or '/'}")
    return found


def test_no_admin_api_url_is_served_by_anything_but_fastapi_routes(test_settings: Settings) -> None:
    assert _not_fastapi_routes(create_app(test_settings)) == []

    def extra(route: BaseRoute) -> list[str]:
        app = create_app(test_settings)
        app.router.routes.append(route)
        return _not_fastapi_routes(app)

    page = PlainTextResponse("x")
    assert extra(Route("/admin/api/plain", lambda request: page)) == ["Route /admin/api/plain"]
    assert extra(Mount("/admin/api/files", app=page)) == ["Mount /admin/api/files"]
    assert extra(Mount("/admin", app=page)) == ["Mount /admin"]
    assert extra(Mount("", app=page)) == ["Mount /"]
    assert extra(Mount("/static", app=page)) == []
    assert extra(Route("/admin/apiary", lambda request: page)) == []
