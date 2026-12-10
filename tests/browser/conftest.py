"""Browser tests: the built React app in headless Chromium, against Act-CI started in-process.

Run them with ``pytest -m browser`` after building the app (``npm run build`` in ``frontend/``).
They're skipped in the default run, and when the build or Playwright is missing; set
``ACT_CI_REQUIRE_BROWSER_TESTS=1`` (as CI does) to fail instead of skipping.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import socket
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import pytest

REPO = Path(__file__).resolve().parents[2]
BUILD_DIRS = (REPO / "frontend" / "dist", REPO / "src" / "act_ci" / "static" / "app")

# Page URLs the smoke tests serve, and the same pages as app routes. The app has no such pages,
# so it shows them as "not found", which is what the tests exercise. The server only serves a
# build whose routes match its page URLs, so the tests use a copy of the build whose manifest
# lists exactly these.
TEST_PAGES = {
    "/spa-smoke": "/spa-smoke",
    "/spa-smoke/{item}": "/spa-smoke/:item",
    "/spa-theme": "/spa-theme",
    # The app's real pages (server pattern: app route), served by the app in these tests only
    # until the switch (ACT-50).
    "/": "/",
    "/runs": "/runs",
    "/runs/{run_id}": "/runs/:runId",
    # ACT-48: the app's Repositories, Limits and Schedules pages.
    "/repos": "/repos",
    "/repos/{repo_id}/limits": "/repos/:repoId/limits",
    "/repos/{repo_id}/schedules": "/repos/:repoId/schedules",
    # ACT-49's pages.
    "/tokens": "/tokens",
    "/activity": "/activity",
    "/backup": "/backup",
    "/github": "/github",
    "/impact": "/impact",
}

# POST-only server actions whose URLs an app page's pattern would also match ("/runs/{run_id}"
# matches "/runs/trigger"), so the server refuses the pattern while they exist. /admin/api
# replaces them; ACT-50 removes them. The tests remove them first.
REPLACED_POST_ROUTES = frozenset({"/runs/trigger", "/runs/clear-logs"})


def copy_build_with_test_routes(build_dir: Path, target: Path) -> Path:
    shutil.copytree(build_dir, target)
    manifest_path = target / "build-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["routes"] = sorted(TEST_PAGES.values())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return target


def find_build() -> Path | None:
    candidates = [Path(os.environ["ACT_CI_UI_DIST"])] if os.environ.get("ACT_CI_UI_DIST") else []
    for folder in [*candidates, *BUILD_DIRS]:
        if (folder / "build-manifest.json").is_file():
            return folder
    return None


def _required() -> bool:
    return os.environ.get("ACT_CI_REQUIRE_BROWSER_TESTS") == "1"


def _unavailable() -> str | None:
    if find_build() is None:
        return "no frontend build: run `npm ci && npm run build` in frontend/"
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return "Playwright isn't installed: pip install playwright && playwright install chromium"
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    browser_items = [item for item in items if item.get_closest_marker("browser")]
    if not browser_items:
        return
    if "browser" not in (config.option.markexpr or ""):
        reason: str | None = "browser tests run only with -m browser"
    else:
        reason = _unavailable()
        if reason and _required():
            raise pytest.UsageError(f"Browser tests are required but can't run: {reason}")
    if reason:
        for item in browser_items:
            item.add_marker(pytest.mark.skip(reason=reason))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class LiveApp:
    url: str
    app: Any
    build_dir: Path


BROWSER_TEST_PASSWORD = "browser-test-password-0123456789"


@contextmanager
def start_live_app(*, password: bool = False, **overrides: Any) -> Iterator[LiveApp]:
    """Act-CI on 127.0.0.1 in this process, serving the built app. No worker, no Docker.
    ``overrides`` replace Settings fields (for example ``artifacts_max_mb``)."""
    import uvicorn

    from act_ci.app import create_app
    from act_ci.config import Settings

    found = find_build()
    assert found is not None
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="actci-browser-") as td:
        build_dir = copy_build_with_test_routes(found, Path(td) / "app")
        settings = Settings(
            data_dir=Path(td) / "data",
            host="127.0.0.1",
            port=port,
            docker_host="unix:///nonexistent/docker.sock",
            act_binary="act",
            git_binary="git",
            docker_binary="docker",
            master_key_env="browser-test-master-key-0123456789abcdef0123",
            csrf_secret_env="browser-test-csrf-secret-0123456789abcdef01",
            admin_password_env=BROWSER_TEST_PASSWORD if password else None,
            allow_local_repos=True,
            prune_interval_seconds=0,
            prune_until="168h",
            enable_worker=False,
        )
        if overrides:
            settings = dataclasses.replace(settings, **overrides)
        app = create_app(settings)
        app.state.spa.dist_dir = build_dir
        app.router.routes[:] = [
            r for r in app.router.routes if getattr(r, "path", None) not in REPLACED_POST_ROUTES
        ]
        app.state.spa.add_pages(TEST_PAGES)
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                raise RuntimeError("Act-CI didn't start for the browser tests")
            time.sleep(0.05)
        try:
            yield LiveApp(url=f"http://127.0.0.1:{port}", app=app, build_dir=build_dir)
        finally:
            server.should_exit = True
            thread.join(timeout=10)


@pytest.fixture(scope="module")
def live_app() -> Iterator[LiveApp]:
    """Act-CI on 127.0.0.1 in this process, serving the built app. No worker, no Docker."""
    with start_live_app() as app:
        yield app


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch()
        except Error as exc:
            if _required():
                raise
            pytest.skip(f"Chromium isn't available: run `playwright install chromium` ({exc})")
        try:
            yield chromium
        finally:
            chromium.close()
