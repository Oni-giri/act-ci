"""Every ``/admin/api`` router, for the generated schema and the tests. ``app.py`` includes
every one of them; a page area with its own routes module adds its router here too (one line)."""

from __future__ import annotations

from fastapi import APIRouter

from act_ci import admin_api_repos, admin_api_runs
from act_ci.admin_api import admin_api_router
from act_ci.admin_api_admin import admin_pages_router

ADMIN_API_ROUTERS: tuple[APIRouter, ...] = (
    admin_api_router,
    admin_api_runs.router,
    admin_api_repos.router,
    admin_pages_router,
)
