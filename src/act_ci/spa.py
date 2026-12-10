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
  A damaged build (unreadable, inconsistent, missing files, or routes that don't match the
  server's page URLs) gets its own ``503`` and is logged at startup.
- Page patterns may never shadow another route: each is checked against the app's real routes.
- A browser asking for an unknown URL outside the reserved prefixes gets ``index.html`` with a
  ``404`` status, after the same access check, so the app shows its "Page not found" page in the
  shell (``not_found_page``). Other clients, and reserved URLs, get the usual JSON ``404``.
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
from typing import Iterable, Iterator, Sequence

from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette._utils import get_route_path
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Mount, Route, WebSocketRoute, compile_path

from act_ci.admin_auth import AdminLoginRedirect
from act_ci.models import ApiError
from act_ci.ui_routes import _require_admin_ui

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).parent / "static" / "app"
MANIFEST_NAME = "build-manifest.json"
ASSETS_ROUTE = "/ui-assets/app/{asset_path:path}"
BUILD_HEADER = "X-Act-CI-Build"

# Page URLs served by the React app, as Starlette path patterns: every admin page except login
# (ACT-50). They must cover exactly the app's routes (``routes`` in the build manifest, from
# frontend/src/routePaths.ts), or the build counts as damaged; see ``check_routes``. Query strings
# (?repo=, ?status=, ?edit=, limit and offset) are the app's: any query is served the same page.
SPA_PAGE_PATTERNS: tuple[str, ...] = (
    "/",
    "/runs",
    "/runs/{run_id}",
    "/repos",
    "/repos/{repo_id}/limits",
    "/repos/{repo_id}/schedules",
    "/impact",
    "/tokens",
    "/github",
    "/activity",
    "/backup",
)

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
# A file the manifest lists: always directly in assets/.
LISTED_FILE = re.compile(r"assets/[A-Za-z0-9_][A-Za-z0-9_.-]*")
# Page patterns: each part is plain text or exactly one "{name}" (no convertors, no ":path").
PAGE_LITERAL = re.compile(r"[A-Za-z0-9._~-]+")
PAGE_PARAM = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
# The app's routes, in React Router syntax: plain text or ":name" parts.
CLIENT_PARAM = re.compile(r":[A-Za-z_][A-Za-z0-9_]*")
BUILD_ID = re.compile(r"[0-9a-f]{8,64}")
SHA256_BASE64 = re.compile(r"[A-Za-z0-9+/]{43}=")
INLINE_SCRIPT = re.compile(r"<script\b([^>]*)>([\s\S]*?)</script\s*>", re.IGNORECASE)
SCRIPT_SRC = re.compile(r"\bsrc\s*=", re.IGNORECASE)
BUILD_META = re.compile(r'<meta\s+name="act-ci-build"\s+content="([^"]*)"\s*/?>', re.IGNORECASE)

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
DAMAGED_BUILD_HTML = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Act-CI: web interface damaged</title></head>
<body><h1>The web interface's files are damaged</h1>
<p>This copy of Act-CI has a web interface build, but it's incomplete or doesn't match this
server, so this page can't be shown. The API and MCP still work.</p>
<p>The server log says what's wrong. Reinstall the Docker image, or, when running from source,
build the interface again (<code>npm ci &amp;&amp; npm run build</code> in <code>frontend/</code>) and
copy all of <code>frontend/dist</code> to <code>src/act_ci/static/app</code>. See
frontend/DEVELOPMENT.md.</p>
</body></html>
"""
MISSING_BUILD_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    **SECURITY_HEADERS,
}


def check_admin_access(request: Request) -> None:
    """The admin access check for the app's pages and files.

    The same check as the login page, downloads and ``/healthz`` (``admin_auth.require_admin_ui``):
    a signed-out ``GET`` redirects to the login page, bearer tokens are refused and recorded.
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


def load_build(dist_dir: Path, page_patterns: Sequence[str] | None = None) -> SpaBuild | None:
    """Read a build, or ``None`` when there isn't one. Raises ``BuildError`` when it's damaged.

    ``page_patterns`` are the page URLs the server serves (``SPA_PAGE_PATTERNS`` by default); the
    build's routes must match them (``check_routes``).
    """
    if page_patterns is None:
        page_patterns = SPA_PAGE_PATTERNS
    try:
        return _read_build(dist_dir, page_patterns)
    except BuildError:
        raise
    except Exception as exc:  # noqa: BLE001 - any problem reading it means it can't be served
        # OSError, UnicodeDecodeError, RecursionError from a deeply nested manifest, and so on.
        raise BuildError(f"can't read the build: {type(exc).__name__}: {exc}") from exc


def _read_build(dist_dir: Path, page_patterns: Sequence[str]) -> SpaBuild | None:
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
    # index.html and the manifest come from the same build (the app compares this ID with the
    # server's to notice upgrades).
    if BUILD_META.findall(html) != [build_id]:
        raise BuildError("index.html's <meta name=\"act-ci-build\"> doesn't match the manifest's build_id")
    # The CSP allows exactly one inline script. Check it's the one the manifest names, so a
    # mismatched copy fails here rather than leaving the page without its theme.
    scripts = inline_scripts(html)
    if len(scripts) != 1 or script_hash(scripts[0]) != theme_hash:
        raise BuildError("index.html's inline script doesn't match the build manifest")
    _check_listed_files(dist_dir, manifest, html)
    routes = manifest.get("routes")
    if not isinstance(routes, list) or not all(isinstance(r, str) for r in routes):
        raise BuildError("the build manifest has no list of routes")
    check_routes(page_patterns, routes)
    return SpaBuild(build_id=build_id, index_html=index_html, csp=content_security_policy(theme_hash))


def _check_listed_files(dist_dir: Path, manifest: dict, html: str) -> None:
    """The entry and every file the manifest lists exist, so a partial copy fails here."""
    entry = manifest.get("entry")
    if not isinstance(entry, str) or not LISTED_FILE.fullmatch(entry):
        raise BuildError("the build manifest has no valid entry")
    if f'src="/ui-assets/app/{entry}"' not in html:
        raise BuildError(f"index.html doesn't load the manifest's entry, {entry}")
    listed: list[str] = [entry]
    for key in ("first_load_js", "lazy_js", "css"):
        names = manifest.get(key)
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise BuildError(f"the build manifest has no valid {key} list")
        listed.extend(names)
    if entry not in manifest["first_load_js"]:
        raise BuildError("the build manifest's first_load_js doesn't include its entry")
    assets_dir = (dist_dir / "assets").resolve()
    for name in listed:
        if not LISTED_FILE.fullmatch(name):
            raise BuildError(f"the build manifest lists a bad file name: {name!r}")
        path = dist_dir / name
        if not path.is_file():
            raise BuildError(f"the build is missing {name}")
        # The asset route refuses files that resolve outside assets/, so they'd be missing too.
        if path.resolve().parent != assets_dir:
            raise BuildError(f"{name} is a link to outside the build")


def _route_key(parts: Iterable[str], is_param) -> str:
    return "/" + "/".join(":" if is_param(part) else part for part in parts)


def page_pattern_key(pattern: str) -> str:
    """A server page pattern with its parameter names removed: "/runs/{run_id}" -> "/runs/:"."""
    parts = [] if pattern == "/" else pattern[1:].split("/")
    return _route_key(parts, PAGE_PARAM.fullmatch)


def client_route_key(route: str) -> str:
    """One of the app's routes with its parameter names removed: "/runs/:runId" -> "/runs/:"."""
    parts = [] if route == "/" else route[1:].split("/") if route.startswith("/") else [""]
    for part in parts:
        if not (PAGE_LITERAL.fullmatch(part) or CLIENT_PARAM.fullmatch(part)):
            raise BuildError(f"the build manifest has a route the server can't serve: {route!r}")
    return _route_key(parts, CLIENT_PARAM.fullmatch)


def check_routes(page_patterns: Sequence[str], routes: Sequence[str]) -> None:
    """Refuse a build whose routes differ from the server's page URLs.

    Before the switch (no page patterns) the Jinja pages own every URL, so any routes are fine.
    After it, the two lists must match exactly: a server page the app doesn't know would show
    its "not found" page, and an app page the server doesn't serve would break on refresh.
    """
    client = {client_route_key(route): route for route in routes}
    if not page_patterns:
        return
    served = {page_pattern_key(pattern): pattern for pattern in page_patterns}
    only_server = sorted(served[k] for k in served.keys() - client.keys())
    only_app = sorted(client[k] for k in client.keys() - served.keys())
    if only_server or only_app:
        raise BuildError(
            "the app's routes don't match the server's page URLs (SPA_PAGE_PATTERNS): "
            f"served but not in the app: {only_server or 'none'}; "
            f"in the app but not served: {only_app or 'none'}"
        )


def check_packaged_build(dist_dir: Path | None = None) -> str:
    """Check the build shipped in the package (the Docker image runs this). Returns its ID.

    Raises ``BuildError`` when the build is missing or damaged.
    """
    folder = APP_DIR if dist_dir is None else dist_dir
    build = load_build(folder)
    if build is None:
        raise BuildError(f"there's no web interface build in {folder}")
    print(f"Web interface build {build.build_id} in {folder} is complete.")
    return build.build_id


def validate_page_pattern(pattern: str) -> str:
    """Refuse patterns that could serve index.html for API, MCP, asset or download URLs."""
    if not pattern.startswith("/") or pattern.startswith("//"):
        raise ValueError(f"SPA page patterns start with one '/': {pattern!r}")
    if ":path}" in pattern:
        raise ValueError(f"SPA page patterns can't use ':path', which matches any depth: {pattern!r}")
    if pattern != "/":
        for part in pattern[1:].split("/"):
            if not (PAGE_LITERAL.fullmatch(part) or PAGE_PARAM.fullmatch(part)):
                raise ValueError(
                    f"Each part of an SPA page pattern is plain text or one {{name}}: {pattern!r}"
                )
    fixed = pattern.split("{", 1)[0]
    for reserved in RESERVED_PREFIXES:
        # Umbrel lets "/api..." through without its login, so compare plain string prefixes.
        if fixed.startswith(reserved) or (fixed != pattern and reserved.startswith(fixed)):
            raise ValueError(f"SPA page pattern {pattern!r} could match {reserved} URLs")
    return pattern


def is_reserved_path(path: str) -> bool:
    """Whether a URL belongs to the API, MCP, assets, login or downloads: never a page."""
    return any(path.startswith(reserved) for reserved in RESERVED_PREFIXES)


def wants_html(request: Request) -> bool:
    """Whether the client is a browser asking for a page (``Accept`` names HTML)."""
    accept = request.headers.get("accept", "").lower()
    return "text/html" in accept or "application/xhtml+xml" in accept


# ---- Page patterns against the app's other routes ----


@dataclass(frozen=True)
class _FlatRoute:
    """One route as the app dispatches it: its full path, methods and original route."""

    path: str
    methods: frozenset[str] | None
    original: BaseRoute
    regex: re.Pattern[str]

    @classmethod
    def of(cls, path: str, methods: frozenset[str] | None, original: BaseRoute) -> "_FlatRoute":
        return cls(path, methods, original, compile_path(path)[0])


def _flat_routes(routes: Sequence[BaseRoute]) -> Iterator[_FlatRoute]:
    """Every HTTP route in dispatch order, with included routers' prefixes applied."""
    try:  # FastAPI 0.16x keeps included routers nested; older versions copy their routes.
        from fastapi.routing import iter_route_contexts
    except ImportError:  # pragma: no cover - depends on the FastAPI version
        contexts: Iterable[object] = routes
    else:
        contexts = iter_route_contexts(routes)
    for context in contexts:
        original = getattr(context, "original_route", context)
        if isinstance(original, WebSocketRoute):
            continue
        path = getattr(context, "path", None)
        if not isinstance(path, str):
            continue
        if isinstance(original, Mount):
            # A mount owns everything under its path.
            yield _FlatRoute.of(path.rstrip("/") + "/{path:path}", None, original)
            continue
        methods = getattr(context, "methods", None)
        yield _FlatRoute.of(path, frozenset(methods) if methods else None, original)


def _is_page(route: BaseRoute) -> bool:
    """A server-rendered page (GET, HTML): the kind of route the app's pages replace."""
    if not isinstance(route, APIRoute) or "GET" not in (route.methods or set()):
        return False
    response_class = getattr(route.response_class, "value", route.response_class)
    return isinstance(response_class, type) and issubclass(response_class, HTMLResponse)


_SAMPLES = {"int": "1", "float": "1.0", "uuid": "00000000-0000-0000-0000-000000000001"}
_ROUTE_PARAM = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*(?::([a-z]+))?\}")


def _sample(convertor: str | None) -> str:
    return _SAMPLES.get(convertor or "str", "act-ci-sample")


def _witness(pattern: str, route_path: str) -> str:
    """A URL the page pattern matches that is as close to the route's path as possible.

    Where the pattern has a parameter, use the route's text there, so "/runs/{run_id}" against
    "/runs/trigger" gives "/runs/trigger". Matching the URL against the real routes decides.
    """
    page_parts = [] if pattern == "/" else pattern[1:].split("/")
    route_parts = route_path.lstrip("/").split("/")
    out: list[str] = []
    rest = False
    for i, part in enumerate(page_parts):
        other = None if rest or i >= len(route_parts) else route_parts[i]
        if other is not None and re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*:path\}", other):
            rest, other = True, None
        if not PAGE_PARAM.fullmatch(part):
            out.append(part)
        elif other is None:
            out.append(_sample(None))
        else:
            out.append(_ROUTE_PARAM.sub(lambda m: _sample(m.group(1)), other))
    return "/" + "/".join(out)


def _get_handler(routes: Sequence[_FlatRoute], path: str) -> _FlatRoute | None:
    """The route a GET for this path reaches (or the one answering 405), like Starlette's router."""
    partial: _FlatRoute | None = None
    for route in routes:
        if route.regex.match(path) is None:
            continue
        if route.methods is None or "GET" in route.methods:
            return route
        if partial is None:
            partial = route
    return partial


def page_pattern_conflicts(pattern: str, routes: Sequence[BaseRoute]) -> list[str]:
    """The app's routes a page pattern would take GET requests from (empty when it's safe).

    A page pattern is served ahead of the other routes, so it must never match a URL whose GET
    another route answers today: a download, ``/live``, an action that only accepts POST (whose
    GET is a 405 today), and so on. Server-rendered pages don't count; the app replaces them.
    """
    others = [r for r in _flat_routes(routes) if not isinstance(r.original, _SpaPageRoute)]
    page_regex = compile_path(pattern)[0]
    conflicts: set[str] = set()
    for route in others:
        url = _witness(pattern, route.path)
        if page_regex.match(url) is None:
            continue
        handler = _get_handler(others, url)
        if handler is not None and not _is_page(handler.original):
            methods = ",".join(sorted(handler.methods)) if handler.methods else "any method"
            conflicts.add(f"{handler.path} ({methods})")
    return sorted(conflicts)


class _SpaPageRoute(Route):
    """A route serving index.html for one page pattern."""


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
        """Serve index.html at these URL patterns, ahead of any route added later.

        Each pattern is checked against the app's routes so far; ``check_pages`` checks them
        again once every route is in place.
        """
        routes = self._app.router.routes
        for pattern in patterns:
            validate_page_pattern(pattern)
            self._refuse_conflicts(pattern)
            route = _SpaPageRoute(pattern, self.page, methods=["GET"], include_in_schema=False)
            routes.insert(routes.index(self._last_route) + 1, route)
            self._last_route = route
            self.page_patterns.append(pattern)

    def check_pages(self) -> None:
        """Refuse page patterns that would shadow another route. ``create_app`` calls it last."""
        for pattern in self.page_patterns:
            self._refuse_conflicts(pattern)

    def _refuse_conflicts(self, pattern: str) -> None:
        conflicts = page_pattern_conflicts(pattern, self._app.router.routes)
        if conflicts:
            raise ValueError(
                f"SPA page pattern {pattern!r} would take GET requests from: {', '.join(conflicts)}"
            )

    # ---- Build ----

    def _state(self) -> SpaBuild | BuildError | None:
        key = (str(self.dist_dir), tuple(self.page_patterns)) + tuple(
            _stat_key(self.dist_dir / name) for name in ("index.html", MANIFEST_NAME)
        )
        with self._lock:
            if key != self._cache_key:
                try:
                    self._cache = load_build(self.dist_dir, self.page_patterns)
                except Exception as exc:  # noqa: BLE001 - load_build already wraps; be sure
                    if not isinstance(exc, BuildError):
                        exc = BuildError(f"can't read the build: {type(exc).__name__}: {exc}")
                    logger.error(
                        "The web interface build in %s is damaged, so its pages return 503: %s",
                        self.dist_dir,
                        exc,
                    )
                    self._cache = exc
                self._cache_key = key
            return self._cache

    def check_at_startup(self) -> None:
        """Read the build once at startup and log what was found. Never raises.

        A damaged build is logged as an error (by ``_state``), so it shows up straight away
        rather than on the first page visit. It doesn't stop Act-CI: the API, MCP and runs work
        without the web interface.
        """
        try:
            state = self._state()
        except Exception:
            logger.exception("Couldn't check the web interface build in %s", self.dist_dir)
            return
        if isinstance(state, SpaBuild):
            logger.info("Web interface build %s in %s", state.build_id, self.dist_dir)
        elif state is None:
            log = logger.warning if self.page_patterns else logger.info
            log("No web interface build in %s; its pages return 503", self.dist_dir)

    def build(self) -> SpaBuild | None:
        state = self._state()
        return state if isinstance(state, SpaBuild) else None

    # ---- Handlers ----

    async def page(self, request: Request) -> Response:
        check_admin_access(request)
        build = self._state()
        if not isinstance(build, SpaBuild):
            return Response(
                DAMAGED_BUILD_HTML if isinstance(build, BuildError) else MISSING_BUILD_HTML,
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

    async def not_found_page(self, request: Request) -> Response | None:
        """The app's "Page not found" page (``index.html``, status ``404``) for a browser asking
        for an unknown URL, or ``None`` for the usual ``404``.

        Only for ``GET``/``HEAD`` from a browser (``Accept: text/html``), never for a reserved
        URL (``/api``, ``/mcp``, ``/admin/api``, ``/ui-assets``, downloads), only with a good
        build, and only after the access check: signed out goes to the login page; refused
        clients and bearer tokens get the plain ``404``, so it reveals nothing to them.
        """
        if request.method not in ("GET", "HEAD") or not wants_html(request):
            return None
        if is_reserved_path(get_route_path(request.scope)):
            return None
        try:
            check_admin_access(request)
        except AdminLoginRedirect as redirect:
            return RedirectResponse(redirect.location, status_code=303)
        except ApiError:
            return None
        build = self._state()
        if not isinstance(build, SpaBuild):
            return None
        headers = {
            "Cache-Control": "no-store",
            "Content-Security-Policy": build.csp,
            BUILD_HEADER: build.build_id,
            **SECURITY_HEADERS,
        }
        body = b"" if request.method == "HEAD" else build.index_html
        return Response(body, status_code=404, media_type="text/html", headers=headers)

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
    page_patterns: Iterable[str] | None = None,
) -> SpaServer:
    """Add the app's routes. Call it before including routers that also serve ``/ui-assets``,
    and call ``app.state.spa.check_pages()`` once every route is in place."""
    server = SpaServer(app, dist_dir)
    server.install_routes()
    server.add_pages(SPA_PAGE_PATTERNS if page_patterns is None else page_patterns)
    app.state.spa = server
    return server


def build_id(app: FastAPI) -> str | None:
    """The ID of the build being served, for the ``X-Act-CI-Build`` header, or ``None``."""
    server: SpaServer | None = getattr(app.state, "spa", None)
    build = server.build() if server is not None else None
    return build.build_id if build is not None else None
