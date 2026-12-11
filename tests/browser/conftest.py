"""Browser tests: the built React app in a headless browser, against Act-CI started in-process.

Run them with ``pytest -m browser`` after building the app (``npm run build`` in ``frontend/``).
Chromium by default; ``--browser-name firefox`` (or ``webkit``, or ``chromium,firefox,webkit``)
picks the engines (``playwright install <name>`` first).
They're skipped in the default run, and when the build or Playwright is missing; set
``ACT_CI_REQUIRE_BROWSER_TESTS=1`` (as CI does) to fail instead of skipping.
"""

from __future__ import annotations

import dataclasses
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
    from act_ci.cli import KEEP_ALIVE_SECONDS
    from act_ci.config import Settings

    found = find_build()
    assert found is not None
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="actci-browser-") as td:
        # An unchanged copy, so a rebuild during the run can't change files under the tests.
        build_dir = Path(shutil.copytree(found, Path(td) / "app"))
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
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False,
                # As the real server (cli.py): idle connections outlive every poll.
                timeout_keep_alive=KEEP_ALIVE_SECONDS,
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


BROWSER_NAMES = ("chromium", "firefox", "webkit")


def browser_names(config: pytest.Config) -> list[str]:
    """The engines ``--browser-name`` asks for (chromium by default), in order, without repeats."""
    names: list[str] = []
    for value in config.getoption("--browser-name") or ["chromium"]:
        for name in (n.strip().lower() for n in value.split(",")):
            if name not in BROWSER_NAMES:
                raise pytest.UsageError(f"--browser-name: {name!r} isn't one of {', '.join(BROWSER_NAMES)}")
            if name not in names:
                names.append(name)
    return names


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    # Several engines: every browser test runs once in each, with its own app (module fixtures
    # that depend on ``browser_name``), so data one engine's tests change can't affect another's.
    names = browser_names(metafunc.config)
    if len(names) > 1 and "browser_name" in metafunc.fixturenames:
        metafunc.parametrize("browser_name", names, scope="module")


@pytest.fixture(scope="module")
def browser_name(request: pytest.FixtureRequest) -> str:
    """The one engine asked for (several are parametrized by ``pytest_generate_tests``)."""
    return browser_names(request.config)[0]


@pytest.fixture(scope="module")
def live_app(browser_name: str) -> Iterator[LiveApp]:
    """Act-CI on 127.0.0.1 in this process, serving the built app. No worker, no Docker."""
    with start_live_app() as app:
        yield app


@pytest.fixture(scope="module")
def browser(browser_name: str) -> Iterator[Any]:
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as pw:
        try:
            launched = getattr(pw, browser_name).launch()
        except Error as exc:
            if _required():
                raise
            pytest.skip(f"{browser_name} isn't available: run `playwright install {browser_name}` ({exc})")
        if browser_name == "firefox":
            _hide_aria_element_reflection(launched)
        try:
            yield launched
        finally:
            launched.close()


# Playwright 1.65's Firefox (159) crashes the page (SIGSEGV) when page script reads
# ``ariaLabelledByElements`` after Playwright's role queries (get_by_role with a name) read it from
# their isolated world. The app never reads these properties, but axe and Playwright's main-world
# helpers do; without them both fall back to the ``aria-*`` id attributes. Playwright's isolated
# world still sees the browser's own properties. Only ``browser.new_context`` is patched: the tests
# make every page from a context.
_NO_ARIA_ELEMENTS = """for (const k of Object.getOwnPropertyNames(Element.prototype)) {
  if (/^aria[A-Z]\\w*Elements?$/.test(k)) delete Element.prototype[k];
}"""


def _hide_aria_element_reflection(browser: Any) -> None:
    new_context = browser.new_context

    def patched_new_context(*args: Any, **kwargs: Any) -> Any:
        context = new_context(*args, **kwargs)
        context.add_init_script(_NO_ARIA_ELEMENTS)
        return context

    browser.new_context = patched_new_context
