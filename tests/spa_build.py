"""A small fake React build for Level 1 tests, so page URLs serve index.html without Node.

``write_build`` writes one, with the app's real routes by default (``spa.SPA_PAGE_PATTERNS``),
plus any extra page patterns a test serves with ``SpaServer.add_pages``. ``tests/conftest.py``
gives every ``app_instance`` one; ``tests/test_spa.py`` checks serving in detail.
"""

from __future__ import annotations

import gzip
import json
import re
from pathlib import Path

from act_ci.spa import SPA_PAGE_PATTERNS, script_hash


def client_route(pattern: str) -> str:
    """A server page pattern as the app's route: "/runs/{run_id}" -> "/runs/:run_id"."""
    return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", r":\1", pattern)


# The app's real routes, as the build manifest lists them.
APP_ROUTES = [client_route(p) for p in SPA_PAGE_PATTERNS]
INDEX_MARKER = '<div id="root">'

THEME_SCRIPT = '\n  (function () { document.documentElement.setAttribute("data-theme", "dark"); })();\n'
BUILD_ID = "0123456789abcdef0123"
JS = b"console.log('app');\n" * 200
CSS = b"body { color: red; }\n" * 100
# Extra test-only pages test_spa.py serves (add_pages), and every route the build lists for them.
PAGES = ["/spa-test", "/spa-test/{item}"]
ROUTES = sorted([*APP_ROUTES, "/spa-test", "/spa-test/:item"])
ENTRY = "assets/index-AbCd1234.js"
# The first-load reads script Firefox and WebKit get (ACT-51, frontend/src/early.ts).
EARLY = "assets/early-Ee12Rr34.js"


def write_build(
    dist: Path,
    *,
    build: str = BUILD_ID,
    theme: str = THEME_SCRIPT,
    routes: list[str] | None = None,
) -> Path:
    assets = dist / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<meta name=\"act-ci-build\" content=\"{build}\">"
        f"<script>{theme}</script>"
        '<script type="module" crossorigin src="/ui-assets/app/assets/index-AbCd1234.js"></script>'
        '</head><body><div id="root"></div></body></html>',
        encoding="utf-8",
    )
    (assets / "index-AbCd1234.js").write_bytes(JS)
    (assets / "index-AbCd1234.js.gz").write_bytes(gzip.compress(JS))
    (assets / "index-Zz_9-xYw.css").write_bytes(CSS)
    (assets / "index-Zz_9-xYw.css.gz").write_bytes(gzip.compress(CSS))
    (assets / "logo-Qq12Ww34.svg").write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    (assets / "unhashed.js").write_bytes(b"1;")
    (assets / "early-Ee12Rr34.js").write_bytes(b"(()=>{})();")
    (dist / "build-manifest.json").write_text(
        json.dumps(manifest_for(build=build, theme=theme, routes=routes)),
        encoding="utf-8",
    )
    return dist


def manifest_for(
    *, build: str = BUILD_ID, theme: str = THEME_SCRIPT, routes: list[str] | None = None
) -> dict:
    return {
        "build_id": build,
        "theme_script_sha256": script_hash(theme),
        "entry": ENTRY,
        "first_load_js": [ENTRY, EARLY],
        "early": EARLY,
        "lazy_js": ["assets/unhashed.js"],
        "css": ["assets/index-Zz_9-xYw.css"],
        "routes": list(APP_ROUTES if routes is None else routes),
        # What index.html preloads (ACT-51): nothing in this fake build.
        "preload": {},
        "param_patterns": {},
    }




def serve_fake_build(app, folder: Path) -> Path:
    """Make an app made with ``create_app`` serve a fake build from ``folder``, as
    ``app_instance`` does, so its page URLs return ``index.html`` (else they return ``503``)."""
    app.state.spa.dist_dir = write_build(folder)
    return folder
