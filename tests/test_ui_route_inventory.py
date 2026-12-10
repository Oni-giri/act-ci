"""Every UI route must have a place in the React UI (ACT-44).

``frontend/route-map.json`` maps each route of ``create_app()`` (except ``/api/v1``, ``/mcp`` and
``/admin/api``, which is the React UI's own data API)
to its React page, its planned ``/admin/api`` endpoint(s), or ``"server"``. Adding, removing or
renaming a UI route without updating the map fails here, so the parity target can't move silently.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from starlette.routing import Mount, Route

ROUTE_MAP = Path(__file__).resolve().parent.parent / "frontend" / "route-map.json"
EXCLUDED_PREFIXES = ("/api/v1/", "/mcp", "/admin/api/")
IGNORED_METHODS = {"HEAD", "OPTIONS"}
API_ENDPOINT = re.compile(r"^(GET|POST|PUT|PATCH|DELETE) /admin/api/[A-Za-z0-9_\-/{}.]+$")
PAGE_PATH = re.compile(r"^/[A-Za-z0-9_\-/:]*$")


def _excluded(path: str) -> bool:
    return path in ("/api/v1", "/admin/api") or path.startswith(EXCLUDED_PREFIXES)


def ui_routes(app) -> set[str]:
    """'METHOD /path' for every route of the app, including routers included with FastAPI 0.165+."""
    found: set[str] = set()

    def add(path: str, methods) -> None:
        if _excluded(path):
            return
        for method in set(methods or ()) - IGNORED_METHODS:
            found.add(f"{method} {path}")

    for item in app.routes:
        if isinstance(item, (APIRoute, Route)):
            add(item.path, item.methods)
        elif isinstance(item, Mount):
            if not _excluded(item.path):
                found.add(f"MOUNT {item.path}")
        elif hasattr(item, "effective_route_contexts"):
            for ctx in item.effective_route_contexts():
                add(ctx.path, ctx.methods)
        else:
            raise AssertionError(f"Unknown route type {type(item).__name__}; teach this test about it")
    return found


def _load_map() -> dict[str, object]:
    def no_duplicates(pairs):
        keys = [k for k, _ in pairs]
        dupes = sorted({k for k in keys if keys.count(k) > 1})
        if dupes:
            raise AssertionError(f"{ROUTE_MAP.name} lists these routes twice: {dupes}")
        return dict(pairs)

    data = json.loads(ROUTE_MAP.read_text(encoding="utf-8"), object_pairs_hook=no_duplicates)
    return data["routes"]


def _shape(path: str) -> str:
    """A path with every parameter replaced, so '/runs/{run_id}' and '/runs/:runId' compare equal."""
    path = re.sub(r"\{[^}]+\}", "{}", path)
    return re.sub(r":[A-Za-z_][A-Za-z0-9_]*", "{}", path)


def test_every_ui_route_is_in_the_route_map(app_instance) -> None:
    routes = ui_routes(app_instance)
    mapped = set(_load_map())
    missing = sorted(routes - mapped)
    stale = sorted(mapped - routes)
    problems = []
    if missing:
        problems.append(
            "These UI routes aren't in frontend/route-map.json. Add each one with its React page "
            "path, its planned /admin/api endpoint, or \"server\":\n  " + "\n  ".join(missing)
        )
    if stale:
        problems.append(
            "frontend/route-map.json names routes the app doesn't have. Remove or rename them:\n  "
            + "\n  ".join(stale)
        )
    assert not problems, "\n\n".join(problems)


def test_route_list_covers_included_routers_and_skips_api_and_mcp(app_instance) -> None:
    routes = ui_routes(app_instance)
    # From ui_router, the React app's pages and backup_router.
    assert {"POST /login", "GET /runs/{run_id}/artifacts/{file_id}", "GET /runs/{run_id}", "GET /github",
            "POST /backup/download"} <= routes
    assert not any(r.split(" ", 1)[1].startswith(("/api/v1", "/mcp")) for r in routes)
    # The app does have those routes; they're left out on purpose.
    everything = {
        ctx.path
        for item in app_instance.routes
        for ctx in (item.effective_route_contexts() if hasattr(item, "effective_route_contexts") else [item])
    }
    assert "/api/v1/runs" in everything and "/mcp" in everything


@pytest.mark.parametrize("route,target", sorted(_load_map().items()))
def test_route_map_entry_is_well_formed(route: str, target: object) -> None:
    method, _, path = route.partition(" ")
    assert method in {"GET", "POST", "PUT", "PATCH", "DELETE", "MOUNT"} and path.startswith("/"), (
        f"{route!r}: keys must be 'METHOD /path'"
    )
    if target == "server":
        return
    if isinstance(target, str) and not API_ENDPOINT.match(target):
        # A React page: only GET routes are pages, and the URL must keep working.
        assert method == "GET", f"{route!r}: only GET routes can map to a React page, got {target!r}"
        assert PAGE_PATH.match(target), f"{route!r}: {target!r} isn't a page path like '/runs/:runId'"
        assert _shape(target) == _shape(path), (
            f"{route!r}: the React page {target!r} must keep today's URL {path!r}"
        )
        return
    endpoints = target if isinstance(target, list) else [target]
    assert endpoints, f"{route!r}: empty endpoint list"
    for endpoint in endpoints:
        assert isinstance(endpoint, str) and API_ENDPOINT.match(endpoint), (
            f"{route!r}: {endpoint!r} must be a page path, 'METHOD /admin/api/...' or \"server\""
        )


def test_route_map_check_reports_missing_and_stale_routes() -> None:
    """The comparison itself: a new route or a removed one is named in the failure."""

    class FakeApp:
        routes = [
            APIRoute("/runs", lambda: None, methods=["GET"]),
            APIRoute("/brand-new", lambda: None, methods=["POST"]),
            APIRoute("/api/v1/runs", lambda: None, methods=["GET"]),
            APIRoute("/mcp", lambda: None, methods=["POST"]),
            APIRoute("/admin/api/runs/{run_id}", lambda: None, methods=["GET"]),
        ]

    assert ui_routes(FakeApp()) == {"GET /runs", "POST /brand-new"}
    with pytest.raises(AssertionError) as exc:
        test_every_ui_route_is_in_the_route_map(FakeApp())
    message = str(exc.value)
    assert "POST /brand-new" in message  # missing from the map
    assert "GET /backup" in message  # in the map, not in the app
