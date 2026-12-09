"""Serves the React admin app: ``index.html`` for its page URLs, and its built files.

The app is built by Vite in ``frontend/`` (see ``frontend/DEVELOPMENT.md``); the Docker image copies
the build to ``static/app/``. ``frontend/scripts/postbuild.mjs`` writes ``build-manifest.json`` next
to ``index.html``, with the build ID and the SHA-256 of the one inline script (the theme script),
which the Content Security Policy allows by hash.

- ``index.html`` is served only for the URL patterns in ``SPA_PAGE_PATTERNS`` (or added with
  ``SpaServer.add_pages``), after the admin access check, with ``no-cache`` and a strict CSP. It
  is never served for ``/api``, ``/mcp``, ``/admin/api`` or ``/ui-assets`` URLs.
- Hashed files under ``/ui-assets/app/assets/`` are cached for a year, with ``.gz`` copies sent to
  clients that accept gzip. Nothing else under ``/ui-assets/app/`` is served.
- Without a build, page URLs return a clear ``503``; the API, MCP and health check don't need it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import BaseRoute, Route

from act_ci.ui_routes import _require_admin_ui

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).parent / "static" / "app"
MANIFEST_NAME = "build-manifest.json"
ASSETS_ROUTE = "/ui-assets/app/{asset_path:path}"
BUILD_HEADER = "X-Act-CI-Build"

# Page URLs served by the React app, as Starlette path patterns such as "/runs/{run_id}". Empty
# until the switch (ACT-50): until then the Jinja pages own every URL.
SPA_PAGE_PATTERNS: tuple[str, ...] = ()

# URLs that must never get index.html: an unknown URL here is a 404, not a page.
RESERVED_PREFIXES = (
    "/api",
    "/mcp",
    "/admin/api",
    "/ui-assets",
    "/healthz",
    "/login",
    "/logout",
    "/backup/download",
)

INDEX_CACHE_CONTROL = "no-cache"
HASHED_CACHE_CONTROL = "public, max-age=31536000, immutable"
# Vite names built files "<name>-<8 character hash>.<ext>".
HASHED_NAME = re.compile(r"[A-Za-z0-9_.-]+-[A-Za-z0-9_-]{8}\.[a-z0-9]+")
SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
BUILD_ID = re.compile(r"[0-9a-f]{8,64}")
SHA256_BASE64 = re.compile(r"[A-Za-z0-9+/]{43}=")
INLINE_SCRIPT = re.compile(r"<script\b([^>]*)>([\s\S]*?)</script\s*>", re.IGNORECASE)
SCRIPT_SRC = re.compile(r"\bsrc\s*=", re.IGNORECASE)

COMPRESSED_TYPES = {".js": "text/javascript", ".css": "text/css"}
OTHER_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".json": "application/json",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}

MISSING_BUILD_HTML = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Act-CI: web interface not built</title></head>
<body><h1>The web interface isn't built</h1>
<p>This copy of Act-CI has no built web interface, so this page can't be shown. The API and MCP
still work.</p>
<p>The Docker image includes the interface. When running from source, build it with
<code>npm ci &amp;&amp; npm run build</code> in <code>frontend/</code>, then copy
<code>frontend/dist</code> to <code>src/act_ci/static/app</code>. See frontend/DEVELOPMENT.md.</p>
</body></html>
"""
MISSING_BUILD_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    **SECURITY_HEADERS,
}


def check_admin_access(request: Request) -> None:
    """The admin access check for the app's pages and files.

    The same check as the Jinja pages. ACT-43 moves it to ``admin_auth.py``; only this function
    needs to change then.
    """
    _require_admin_ui(request)


def content_security_policy(theme_script_sha256: str) -> str:
    return (
        "default-src 'self'; "
        f"script-src 'self' 'sha256-{theme_script_sha256}'; "
        "style-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )


def inline_scripts(html: str) -> list[str]:
    """Every inline ``<script>``'s exact text, like ``frontend/scripts/buildinfo.mjs``."""
    return [m.group(2) for m in INLINE_SCRIPT.finditer(html) if not SCRIPT_SRC.search(m.group(1))]


def script_hash(text: str) -> str:
    return base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


def accepts_gzip(header: str | None) -> bool:
    """Whether an ``Accept-Encoding`` header allows gzip (``q=0`` refuses it)."""
    gzip_q: float | None = None
    any_q: float | None = None
    for part in (header or "").split(","):
        coding, _, params = part.partition(";")
        coding = coding.strip().lower()
        if coding not in ("gzip", "x-gzip", "*"):
            continue
        q = 1.0
        for param in params.split(";"):
            key, _, value = param.partition("=")
            if key.strip().lower() == "q":
                try:
                    q = float(value.strip())
                except ValueError:
                    q = 0.0
        if coding == "*":
            any_q = q
        else:
            gzip_q = q if gzip_q is None else max(gzip_q, q)
    chosen = gzip_q if gzip_q is not None else any_q
    return chosen is not None and chosen > 0


class BuildError(Exception):
    """The build is there but incomplete or damaged."""


@dataclass(frozen=True)
class SpaBuild:
    build_id: str
    index_html: bytes
    csp: str

    @property
    def etag(self) -> str:
        return f'"{self.build_id}"'


def load_build(dist_dir: Path) -> SpaBuild | None:
    """Read a build, or ``None`` when there isn't one. Raises ``BuildError`` when it's damaged."""
    index_path = dist_dir / "index.html"
    manifest_path = dist_dir / MANIFEST_NAME
    if not index_path.is_file() and not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        index_html = index_path.read_bytes()
        html = index_html.decode("utf-8")
    except (OSError, ValueError) as exc:
        raise BuildError(f"can't read the build: {exc}") from exc
    if not isinstance(manifest, dict):
        raise BuildError("the build manifest isn't a JSON object")
    build_id = manifest.get("build_id")
    theme_hash = manifest.get("theme_script_sha256")
    if not isinstance(build_id, str) or not BUILD_ID.fullmatch(build_id):
        raise BuildError("the build manifest has no valid build_id")
    if not isinstance(theme_hash, str) or not SHA256_BASE64.fullmatch(theme_hash):
        raise BuildError("the build manifest has no valid theme_script_sha256")
    # The CSP allows exactly one inline script. Check it's the one the manifest names, so a
    # mismatched copy fails here rather than leaving the page without its theme.
    scripts = inline_scripts(html)
    if len(scripts) != 1 or script_hash(scripts[0]) != theme_hash:
        raise BuildError("index.html's inline script doesn't match the build manifest")
    return SpaBuild(build_id=build_id, index_html=index_html, csp=content_security_policy(theme_hash))


def validate_page_pattern(pattern: str) -> str:
    """Refuse patterns that could serve index.html for API, MCP, asset or download URLs."""
    if not pattern.startswith("/") or pattern.startswith("//"):
        raise ValueError(f"SPA page patterns start with one '/': {pattern!r}")
    if ":path}" in pattern:
        raise ValueError(f"SPA page patterns can't use ':path', which matches any depth: {pattern!r}")
    fixed = pattern.split("{", 1)[0]
    for reserved in RESERVED_PREFIXES:
        # Umbrel lets "/api..." through without its login, so compare plain string prefixes.
        if fixed.startswith(reserved) or (fixed != pattern and reserved.startswith(fixed)):
            raise ValueError(f"SPA page pattern {pattern!r} could match {reserved} URLs")
    return pattern


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate == "*" or candidate.removeprefix("W/") == etag:
            return True
    return False


class SpaServer:
    """Serves one build directory. The build is read again when its files change."""

    def __init__(self, app: FastAPI, dist_dir: Path = APP_DIR) -> None:
        self.dist_dir = dist_dir
        self._app = app
        self._lock = threading.Lock()
        self._cache_key: tuple[object, ...] | None = None
        self._cache: SpaBuild | BuildError | None = None
        self._asset_route = Route(ASSETS_ROUTE, self.asset, methods=["GET"], include_in_schema=False)
        self._last_route: BaseRoute = self._asset_route
        self.page_patterns: list[str] = []

    # ---- Routes ----

    def install_routes(self) -> None:
        self._app.router.routes.append(self._asset_route)

    def add_pages(self, patterns: Iterable[str]) -> None:
        """Serve index.html at these URL patterns, ahead of any route added later."""
        routes = self._app.router.routes
        for pattern in patterns:
            validate_page_pattern(pattern)
            route = Route(pattern, self.page, methods=["GET"], include_in_schema=False)
            routes.insert(routes.index(self._last_route) + 1, route)
            self._last_route = route
            self.page_patterns.append(pattern)

    # ---- Build ----

    def _state(self) -> SpaBuild | BuildError | None:
        key = (str(self.dist_dir),) + tuple(
            _stat_key(self.dist_dir / name) for name in ("index.html", MANIFEST_NAME)
        )
        with self._lock:
            if key != self._cache_key:
                try:
                    self._cache = load_build(self.dist_dir)
                except BuildError as exc:
                    logger.error("The web interface build in %s is unusable: %s", self.dist_dir, exc)
                    self._cache = exc
                self._cache_key = key
            return self._cache

    def build(self) -> SpaBuild | None:
        state = self._state()
        return state if isinstance(state, SpaBuild) else None

    # ---- Handlers ----

    async def page(self, request: Request) -> Response:
        check_admin_access(request)
        build = self.build()
        if build is None:
            return Response(
                MISSING_BUILD_HTML,
                status_code=503,
                media_type="text/html",
                headers=MISSING_BUILD_HEADERS,
            )
        headers = {
            "Cache-Control": INDEX_CACHE_CONTROL,
            "ETag": build.etag,
            "Content-Security-Policy": build.csp,
            BUILD_HEADER: build.build_id,
            **SECURITY_HEADERS,
        }
        if _etag_matches(request.headers.get("if-none-match"), build.etag):
            return Response(status_code=304, headers=headers)
        return Response(build.index_html, media_type="text/html", headers=headers)

    async def asset(self, request: Request) -> Response:
        # Assets need no login, like the rest of /ui-assets, but bearer tokens are still refused.
        check_admin_access(request)
        folder, _, name = str(request.path_params.get("asset_path", "")).partition("/")
        if folder != "assets" or not SAFE_NAME.fullmatch(name) or name.endswith(".gz"):
            return Response(status_code=404)
        assets_dir = (self.dist_dir / "assets").resolve()
        path = (assets_dir / name).resolve()
        if path.parent != assets_dir or not path.is_file():
            return Response(status_code=404)
        suffix = path.suffix.lower()
        media_type = COMPRESSED_TYPES.get(suffix) or OTHER_TYPES.get(suffix) or "application/octet-stream"
        headers = {
            "Cache-Control": HASHED_CACHE_CONTROL if HASHED_NAME.fullmatch(name) else "no-cache",
            "X-Content-Type-Options": "nosniff",
        }
        if suffix in COMPRESSED_TYPES:
            gz_path = path.with_name(name + ".gz")
            if gz_path.is_file():
                headers["Vary"] = "Accept-Encoding"
                if accepts_gzip(request.headers.get("accept-encoding")):
                    headers["Content-Encoding"] = "gzip"
                    return FileResponse(gz_path, media_type=media_type, headers=headers)
        return FileResponse(path, media_type=media_type, headers=headers)


def _stat_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def install_spa(
    app: FastAPI,
    *,
    dist_dir: Path = APP_DIR,
    page_patterns: Iterable[str] = SPA_PAGE_PATTERNS,
) -> SpaServer:
    """Add the app's routes. Call it before including routers that also serve ``/ui-assets``."""
    server = SpaServer(app, dist_dir)
    server.install_routes()
    server.add_pages(page_patterns)
    app.state.spa = server
    return server


def build_id(app: FastAPI) -> str | None:
    """The ID of the build being served, for the ``X-Act-CI-Build`` header, or ``None``."""
    server: SpaServer | None = getattr(app.state, "spa", None)
    build = server.build() if server is not None else None
    return build.build_id if build is not None else None
