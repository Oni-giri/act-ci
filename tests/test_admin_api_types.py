"""The React app's API types are generated from ``/admin/api``'s routes (ACT-46).

``frontend/src/api/openapi.json`` must match the routes, and ``types.ts`` must come from that
schema (it records the schema's SHA-256; the frontend's own test checks its full text with
openapi-typescript). Run ``python scripts/admin_api_types.py`` after changing a route.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from act_ci.admin_api_schema import admin_openapi
from scripts import admin_api_types

ROOT = Path(__file__).resolve().parent.parent


def test_the_committed_schema_and_types_are_up_to_date() -> None:
    assert admin_api_types.problems() == [], (
        "Run `python scripts/admin_api_types.py` and commit frontend/src/api/"
    )
    assert admin_api_types.main(["--check"]) == 0


def test_the_schema_has_admin_api_routes_only_and_its_own_error_shape() -> None:
    schema = admin_openapi()
    assert schema["paths"]
    assert all(path.startswith("/admin/api/") for path in schema["paths"])
    assert schema["info"] == {"title": "Act-CI admin API", "version": "1"}
    names = set(schema["components"]["schemas"])
    # FastAPI's default 422 body isn't what /admin/api sends.
    assert not names & {"HTTPValidationError", "ValidationError"}
    for path, item in schema["paths"].items():
        for method, operation in item.items():
            responses = operation["responses"]
            success = next(code for code in responses if code.startswith("2"))  # 200 or 201
            ok = responses[success]["content"]["application/json"]["schema"]
            assert ok.get("$ref", "").startswith("#/components/schemas/"), (method, path)
            assert responses["4XX"]["content"]["application/json"]["schema"] == {
                "$ref": "#/components/schemas/AdminError"
            }


def test_operation_names_are_the_handlers_names_and_unique() -> None:
    ids = [op["operationId"] for item in admin_openapi()["paths"].values() for op in item.values()]
    assert len(ids) == len(set(ids))
    assert "admin_shell" in ids and "admin_session" in ids


def test_the_schema_is_stable() -> None:
    assert json.dumps(admin_openapi()) == json.dumps(admin_openapi())


def test_the_generator_is_pinned_exactly() -> None:
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    version = package["devDependencies"]["openapi-typescript"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), version
    lock = json.loads((ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["packages"]["node_modules/openapi-typescript"]["version"] == version


def test_ci_checks_the_types_before_the_unit_tests() -> None:
    import yaml

    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "frontend.yml").read_text(encoding="utf-8")
    )
    runs = [step.get("run", "") for step in workflow["jobs"]["frontend"]["steps"]]
    assert "npm run api-types -- --check" in runs
    assert runs.index("npm ci") < runs.index("npm run api-types -- --check") < runs.index("npm test")
