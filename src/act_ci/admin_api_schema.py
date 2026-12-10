"""The OpenAPI schema of ``/admin/api`` alone, for the React app's generated types.

The app's own OpenAPI URL stays off; ``scripts/admin_api_types.py`` writes this schema to
``frontend/src/api/openapi.json``, and ``frontend/scripts/api-types.mjs`` turns it into
``frontend/src/api/types.ts`` with openapi-typescript. Tests fail when either is out of date.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI

from act_ci import admin_api_repos
from act_ci.admin_api import admin_api_router
from act_ci.admin_api_admin import admin_pages_router

# Fixed, so a release doesn't change the schema file; the app sends its version in /session.
SCHEMA_TITLE = "Act-CI admin API"
SCHEMA_VERSION = "1"


def admin_openapi() -> dict[str, Any]:
    """The schema of every ``/admin/api`` route and nothing else."""
    app = FastAPI(
        title=SCHEMA_TITLE, version=SCHEMA_VERSION, openapi_url=None, docs_url=None, redoc_url=None
    )
    app.include_router(admin_api_router)
    app.include_router(admin_api_repos.router)
    app.include_router(admin_pages_router)
    return app.openapi()


def render_admin_openapi() -> str:
    """The schema file's exact text: stable key order, two-space indent, one final newline."""
    return json.dumps(admin_openapi(), indent=2, ensure_ascii=False) + "\n"
