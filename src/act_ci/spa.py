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
- First load (ACT-51): for the page asked for, index.html gets preload hints from the manifest's
  ``preload`` map: the page's code and CSS, and the ``/admin/api`` reads the app makes as soon as
  it starts (the session, the sidebar, and the page's own data when the address has no query
  string). Hints only: no data goes into index.html. The app's first requests reuse them.
  The data hints go to Chromium-based browsers only (``reuses_fetch_preloads``): Firefox and
  WebKit never reuse a fetch preload for the app's requests, so they'd read everything twice.
  They get the manifest's ``early`` script instead (``frontend/src/early.ts``), with the same
  reads in an attribute: it starts them while the app's code loads, and the app takes their
  responses. The response varies on ``User-Agent``, and so does its ETag.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import html as html_lib
import json
import logging
import os
import re
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, Sequence
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette._utils import get_route_path
from starlette.concurrency import run_in_threadpool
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
# Hashed built files kept in memory (SpaServer._file_response): all of them, about 0.6 MB today.
ASSET_CACHE_MAX = 4 * 1024 * 1024
ASSET_CACHE_FILE_MAX = 1024 * 1024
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
HTML_COMMENT = re.compile(r"<!--[\s\S]*?-->")
BUILD_META = re.compile(r'<meta\s+name="act-ci-build"\s+content="([^"]*)"\s*/?>', re.IGNORECASE)
# An /admin/api read the manifest may ask to preload (the path after /admin/api): plain text and
# ":name" parts, and an optional fixed query string. The same rule as frontend/scripts/buildinfo.mjs.
_DATA_PART = r"(?:[A-Za-z0-9._~-]+|:[A-Za-z_][A-Za-z0-9_]*)"
PRELOAD_DATA = re.compile(rf"/{_DATA_PART}(?:/{_DATA_PART})*(?:\?[A-Za-z0-9._~=&-]+)?")
PARAM_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A read a preload provider adds: an encoded path after /admin/api, with an optional query string.
PRELOAD_URL = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*(?:\?[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*)?")
ADMIN_API = "/admin/api"
APP_URL = "/ui-assets/app/"
# encodeURIComponent's unescaped characters, so a filled-in URL is the one the app asks for.
URI_COMPONENT_SAFE = "-_.!~*'()"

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


def reuses_fetch_preloads(user_agent: str | None) -> bool:
    """Whether this browser's fetch() reuses ``<link rel="preload" as="fetch" crossorigin>``.

    Only Chromium does (Chrome, Edge, Opera, Brave, ...: their User-Agent has "Chrome/"). Firefox
    reuses it only for a fetch with the default cache mode and ``redirect: "follow"``, and the app
    needs ``redirect: "manual"`` and ``no-store`` (frontend/src/lib/api.ts); WebKit never reuses a
    CORS-mode fetch preload. There, each hinted read would reach the server twice. Chrome, Edge
    and Firefox on iOS are WebKit and say "CriOS/", "EdgiOS/" or "FxiOS/" instead.
    """
    return "Chrome/" in (user_agent or "")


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


PreloadProvider = Callable[[Request, Mapping[str, str]], Iterable[str]]


@dataclass(frozen=True)
class PagePreload:
    """What index.html preloads for one of the app's pages."""

    route: str  # React Router syntax: "/runs/:runId"
    regex: re.Pattern[str]
    js: tuple[str, ...]
    css: tuple[str, ...]
    data: tuple[str, ...]  # the page's own reads: only for an address without a query string
    layout_data: tuple[str, ...]  # the shell's reads: always


@dataclass(frozen=True)
class SpaBuild:
    build_id: str
    index_html: bytes
    csp: str
    preloads: tuple[PagePreload, ...] = ()
    param_patterns: Mapping[str, re.Pattern[str]] = dataclasses.field(default_factory=dict)
    # Where the hints go in index.html: at the end of <head>, after the app's own files, so the
    # browser asks for code first (it runs first) and data last (it's needed only after that).
    hints_at: int = 0
    # The first-load reads script for browsers that don't reuse fetch preloads (a listed file),
    # and where it goes: before index.html's first stylesheet or module script.
    early: str = ""
    early_at: int = 0

    def match_page(self, path: str) -> tuple[PagePreload, dict[str, str]] | None:
        """The app page at this URL (decoded path) and its parameters, or None."""
        for page in self.preloads:
            match = page.regex.fullmatch(path)
            if match is not None:
                return page, match.groupdict()
        return None

    def index_for(
        self, path: str, query: bool, extra: Sequence[str] = (), fetch_preloads: bool = True
    ) -> bytes:
        """index.html for this page URL (decoded path), with its preload hints.

        ``query``: the address has a query string, so the page's own reads depend on it and
        aren't preloaded. ``extra``: more /admin/api reads (paths after /admin/api) from the
        page's preload provider (SpaServer.add_preload_provider). ``fetch_preloads``: the
        browser reuses fetch preloads (``reuses_fetch_preloads``), so the reads are preload links;
        otherwise the early script starts them. The body depends on the build, the path,
        ``query``, ``fetch_preloads`` and ``extra``: see ``page_etag``.
        """
        found = self.match_page(path)
        if found is None:
            return self.index_html
        page, params = found
        html = self.index_html
        links = self._links(page).encode("utf-8")
        reads = self._reads(page, params, query, extra)
        if reads and not fetch_preloads:
            early = self._early_script(reads).encode("utf-8")
            return html[: self.early_at] + early + html[self.early_at : self.hints_at] + links + html[self.hints_at :]
        if fetch_preloads:
            links += "".join(
                f'<link rel="preload" as="fetch" crossorigin href="{_attr(url)}">' for url in reads
            ).encode("utf-8")
        return html[: self.hints_at] + links + html[self.hints_at :]

    def _links(self, page: PagePreload) -> str:
        """The page's code and CSS: every browser reuses these."""
        links = [f'<link rel="modulepreload" crossorigin href="{_attr(APP_URL + f)}">' for f in page.js]
        links.extend(f'<link rel="stylesheet" crossorigin href="{_attr(APP_URL + f)}">' for f in page.css)
        return "".join(links)

    def _reads(
        self, page: PagePreload, params: Mapping[str, str], query: bool, extra: Sequence[str]
    ) -> list[str]:
        """The /admin/api URLs the app asks for as soon as it starts."""
        filled = [self._fill(item, params) for item in (*page.layout_data, *(() if query else page.data))]
        return [ADMIN_API + url for url in (*filled, *extra) if url is not None]

    def _early_script(self, reads: Sequence[str]) -> str:
        """Firefox and WebKit: early.ts starts the reads. A classic script that blocks the parser,
        ahead of the stylesheets (so it doesn't wait for them): both engines run an async or
        module script only around the end of parsing, after the app's own code has started. The
        browser's preload scanner fetches the rest of the page meanwhile, and the page can't
        show anything before the app's code runs anyway."""
        return (
            f'<script src="{_attr(APP_URL + self.early)}" '
            f'data-act-ci-reads="{_attr(" ".join(reads))}"></script>'
        )

    def _fill(self, item: str, params: Mapping[str, str]) -> str | None:
        """The read's URL with the route's parameters, or None when one isn't a value the app
        always loads (then the app may not ask for it, and an unused preload is an error)."""
        path, sep, query = item.partition("?")
        parts: list[str] = []
        for part in path[1:].split("/"):
            if part.startswith(":"):
                value = params.get(part[1:])
                pattern = self.param_patterns.get(part[1:])
                if value is None or pattern is None or pattern.fullmatch(value) is None:
                    return None
                part = quote(value, safe=URI_COMPONENT_SAFE)
            parts.append(part)
        return "/" + "/".join(parts) + sep + query


def _has_dot_segment(url: str) -> bool:
    """An empty, "." or ".." part (also percent-encoded): a browser would resolve the last two
    out of /admin/api, and no read has the first."""
    parts = url.partition("?")[0].split("/")[1:]
    return any(part.lower().replace("%2e", ".") in ("", ".", "..") for part in parts)


def page_etag(build_id: str, fetch_preloads: bool, extra: Sequence[str] = ()) -> str:
    """index.html's ETag: the build's, the variant (preload links or the early script), and the
    provider's reads when there are some (they depend on the data, not only on the build)."""
    etag = f"{build_id}-{'fetch' if fetch_preloads else 'early'}"
    if extra:
        etag += "-" + hashlib.sha256("\n".join(extra).encode("utf-8")).hexdigest()[:16]
    return f'"{etag}"'


def _attr(value: str) -> str:
    return html_lib.escape(value, quote=True)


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
    param_patterns = _read_param_patterns(manifest)
    preloads = _read_preloads(manifest, routes, param_patterns)
    early = manifest.get("early")
    if not isinstance(early, str) or early not in manifest["first_load_js"] or early == manifest["entry"]:
        raise BuildError("the build manifest has no valid early script")
    # Positions in the markup, not inside a comment (blanked out, same length).
    markup = HTML_COMMENT.sub(lambda m: " " * len(m.group()), html)
    hints_at = markup.find("</head>")
    early_at = min(
        (i for i in (markup.find('<link rel="stylesheet"'), markup.find('<script type="module"')) if i >= 0),
        default=hints_at,
    )
    early_at = min(early_at, hints_at)
    if hints_at < 0 or html.find(f'src="{APP_URL}{manifest["entry"]}"') > hints_at:
        raise BuildError("index.html doesn't load its entry in <head>")
    return SpaBuild(
        build_id=build_id,
        index_html=index_html,
        csp=content_security_policy(theme_hash),
        preloads=preloads,
        param_patterns=param_patterns,
        hints_at=len(html[:hints_at].encode("utf-8")),
        early=early,
        early_at=len(html[:early_at].encode("utf-8")),
    )


def _read_param_patterns(manifest: dict) -> dict[str, re.Pattern[str]]:
    raw = manifest.get("param_patterns")
    if not isinstance(raw, dict):
        raise BuildError("the build manifest has no param_patterns")
    out: dict[str, re.Pattern[str]] = {}
    for name, pattern in raw.items():
        if not isinstance(name, str) or not PARAM_NAME.fullmatch(name) or not isinstance(pattern, str):
            raise BuildError(f"the build manifest has a bad parameter pattern: {name!r}")
        try:
            out[name] = re.compile(f"(?:{pattern})")
        except re.error as exc:
            raise BuildError(f"the build manifest's pattern for :{name} isn't valid: {exc}") from exc
    return out


def _read_preloads(
    manifest: dict, routes: Sequence[str], param_patterns: Mapping[str, re.Pattern[str]]
) -> tuple[PagePreload, ...]:
    """The manifest's ``preload`` map, checked: known pages, listed files, safe reads."""
    raw = manifest.get("preload")
    if not isinstance(raw, dict):
        raise BuildError("the build manifest has no preload map")
    lazy_js = set(manifest["lazy_js"])
    css_files = set(manifest["css"])
    out: list[PagePreload] = []
    for route, entry in raw.items():
        if route not in routes:
            raise BuildError(f"the build manifest preloads for a page it doesn't have: {route!r}")
        if not isinstance(entry, dict):
            raise BuildError(f"the build manifest's preload for {route} isn't an object")
        lists: dict[str, tuple[str, ...]] = {}
        for key in ("js", "css", "data", "layout_data"):
            value = entry.get(key)
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise BuildError(f"the build manifest's preload for {route} has no valid {key} list")
            lists[key] = tuple(value)
        for name in lists["js"]:
            if name not in lazy_js:
                raise BuildError(f"the build manifest preloads {name!r}, which isn't one of its files")
        for name in lists["css"]:
            if name not in css_files:
                raise BuildError(f"the build manifest preloads {name!r}, which isn't one of its files")
        route_params = {part[1:] for part in route.split("/") if part.startswith(":")}
        for item in (*lists["data"], *lists["layout_data"]):
            if not PRELOAD_DATA.fullmatch(item) or _has_dot_segment(item):
                raise BuildError(f"the build manifest preloads a bad /admin/api read: {item!r}")
            for part in item.partition("?")[0].split("/"):
                if part.startswith(":") and (part[1:] not in route_params or part[1:] not in param_patterns):
                    raise BuildError(f"the build manifest's read {item!r} for {route} uses an unknown {part}")
        out.append(PagePreload(route=route, regex=_client_route_regex(route), **lists))
    return tuple(out)


def _client_route_regex(route: str) -> re.Pattern[str]:
    """A regex for one of the app's routes ("/runs/:runId"), matching decoded paths."""
    if route == "/":
        return re.compile("/")
    parts = []
    for part in route[1:].split("/"):
        if CLIENT_PARAM.fullmatch(part):
            parts.append(f"(?P<{part[1:]}>[^/]+)")
        elif PAGE_LITERAL.fullmatch(part):
            parts.append(re.escape(part))
        else:
            raise BuildError(f"the build manifest has a route the server can't serve: {route!r}")
    return re.compile("/" + "/".join(parts))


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

    The two lists must match exactly: a server page the app doesn't know would show its "not
    found" page, and an app page the server doesn't serve would break on refresh. (An empty
    ``page_patterns``, as in tests of other parts, accepts any routes.)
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
    """A server-rendered page (GET, HTML). Only the login page is left (ACT-50)."""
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
    another route answers: a download, the login page, an action that only accepts POST (whose
    GET is a 405), and so on.
    """
    others = [r for r in _flat_routes(routes) if not isinstance(r.original, _SpaPageRoute)]
    page_regex = compile_path(pattern)[0]
    conflicts: set[str] = set()
    for route in others:
        url = _witness(pattern, route.path)
        if page_regex.match(url) is None:
            continue
        handler = _get_handler(others, url)
        if handler is not None:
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
        # Hashed built files read so far, by path: (stat key, bytes). See _file_response.
        self._assets: dict[Path, tuple[tuple[int, int, int], bytes]] = {}
        self._asset_total = 0
        self._preload_providers: dict[str, PreloadProvider] = {}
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

    def add_preload_provider(self, route: str, provider: PreloadProvider) -> None:
        """More /admin/api reads to preload for one of the app's pages (``route`` as in the build
        manifest, "/runs/:runId"), only for its address without a query string.

        ``provider(request, params)`` returns paths after /admin/api, already URL-encoded
        exactly as the app asks for them. Return only reads the app is sure to make as soon as
        the page opens (an unused preload is a console warning and wasted server work). It runs
        in a worker thread for every index.html of that page: keep it to a quick database read.
        """
        self._preload_providers[route] = provider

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
        path = request.scope["path"]
        query = bool(request.scope.get("query_string"))
        fetch_preloads = reuses_fetch_preloads(request.headers.get("user-agent"))
        # The provider reads the database: in a worker thread, like the API's sync routes.
        extra = () if query else await run_in_threadpool(self._extra_preloads, request, build, path)
        etag = page_etag(build.build_id, fetch_preloads, extra)
        headers = {
            "Cache-Control": INDEX_CACHE_CONTROL,
            "ETag": etag,
            "Vary": "User-Agent",
            "Content-Security-Policy": build.csp,
            BUILD_HEADER: build.build_id,
            **SECURITY_HEADERS,
        }
        if _etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=headers)
        body = build.index_for(path, query, extra, fetch_preloads)
        return Response(body, media_type="text/html", headers=headers)

    def _extra_preloads(self, request: Request, build: SpaBuild, path: str) -> tuple[str, ...]:
        if not self._preload_providers:
            return ()
        found = build.match_page(path)
        provider = self._preload_providers.get(found[0].route) if found else None
        if found is None or provider is None:
            return ()
        try:
            extra = tuple(provider(request, found[1]))
        except Exception:  # noqa: BLE001 - hints are optional: the page still works without
            logger.exception("Preload hints for %s failed", found[0].route)
            return ()
        bad = [item for item in extra if not PRELOAD_URL.fullmatch(item) or _has_dot_segment(item)]
        if bad:
            logger.error("Preload hints for %s aren't /admin/api paths: %r", found[0].route, bad)
            return ()
        return extra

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
        if path.parent != assets_dir:
            return Response(status_code=404)
        suffix = path.suffix.lower()
        media_type = COMPRESSED_TYPES.get(suffix) or OTHER_TYPES.get(suffix) or "application/octet-stream"
        hashed = HASHED_NAME.fullmatch(name) is not None
        headers = {
            "Cache-Control": HASHED_CACHE_CONTROL if hashed else "no-cache",
            "X-Content-Type-Options": "nosniff",
        }
        if suffix in COMPRESSED_TYPES:
            gz_path = path.with_name(name + ".gz")
            if _regular_file(gz_path):
                headers["Vary"] = "Accept-Encoding"
                if accepts_gzip(request.headers.get("accept-encoding")):
                    headers["Content-Encoding"] = "gzip"
                    if not _regular_file(path):
                        return Response(status_code=404)
                    return self._file_response(gz_path, hashed, media_type, headers)
        if not _regular_file(path):
            return Response(status_code=404)
        return self._file_response(path, hashed, media_type, headers)

    def _file_response(self, path: Path, hashed: bool, media_type: str, headers: dict[str, str]) -> Response:
        """A built file. Hashed ones (never changed in place) are kept in memory once read: a first
        load asks for several at once, and FileResponse's thread hops made each wait (ACT-51)."""
        if hashed:
            body = self._asset_bytes(path)
            if body is not None:
                return Response(body, media_type=media_type, headers=headers)
        return FileResponse(path, media_type=media_type, headers=headers)

    def _asset_bytes(self, path: Path) -> bytes | None:
        key = _stat_key(path)
        if key is None or key[1] > ASSET_CACHE_FILE_MAX:
            return None
        with self._lock:
            cached = self._assets.get(path)
            if cached is not None and cached[0] == key:
                return cached[1]
        try:
            body = path.read_bytes()
        except OSError:
            return None
        if len(body) != key[1]:
            return None  # changed while read: serve from disk this time
        with self._lock:
            old = self._assets.pop(path, None)
            self._asset_total -= len(old[1]) if old else 0
            if self._asset_total + len(body) > ASSET_CACHE_MAX:
                # A new build replaced the old one's files: start again rather than track use.
                self._assets.clear()
                self._asset_total = 0
            self._assets[path] = (key, body)
            self._asset_total += len(body)
        return body


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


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
