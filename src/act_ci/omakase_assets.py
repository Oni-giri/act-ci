"""Serves Omakase's stylesheet and fonts (``/ui-assets/omakase/``) so browsers keep them.

There is one copy, ``static/omakase/``, used by the Jinja pages, the login page and the React app
(``frontend/index.html``), all at ``/ui-assets/omakase/css/omakase.css?v=<version>``, the version
in ``static/omakase/VERSION``.

- Asked for with that version, the stylesheet is cached for a year (``immutable``): a new Omakase
  comes with a new ``?v=``. It is sent gzipped to clients that accept gzip.
- The stylesheet loads its fonts as ``../fonts/<name>.woff2``. Those URLs get the same ``?v=`` as
  it is sent, so the fonts are cached for a year too, and a new Omakase loads its own.
- Without ``?v=``, or with another version (a tab older than an upgrade), the current file is sent
  with ``no-cache``: the browser checks with the server (an ``ETag``) before using its copy.

Other files under ``/ui-assets/omakase/`` are served as before.
"""

from __future__ import annotations

import gzip
import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from starlette.requests import Request
from starlette.responses import FileResponse, Response

OMAKASE_DIR = Path(__file__).parent / "static" / "omakase"
CSS_PATH = "omakase/css/omakase.css"
FONTS_PREFIX = "omakase/fonts/"

IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"

# Every url(...) in the stylesheet. Only the fonts folder may be referenced (tests check it).
CSS_URL = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""")
FONT_URL = re.compile(r"""url\(\s*(['"]?)(\.\./fonts/[A-Za-z0-9_.-]+\.woff2)\1\s*\)""")


@lru_cache(maxsize=4)
def omakase_version(omakase_dir: Path = OMAKASE_DIR) -> str:
    """The copied release's version, such as ``0.3.0`` (the first word of ``VERSION``)."""
    return (omakase_dir / "VERSION").read_text(encoding="utf-8").split(" ", 1)[0].strip()


@dataclass(frozen=True)
class Stylesheet:
    body: bytes
    gzipped: bytes
    etag: str


def versioned_css(css: str, version: str) -> str:
    """The stylesheet with ``?v=<version>`` on each font URL."""
    return FONT_URL.sub(lambda m: f'url("{m.group(2)}?v={version}")', css)


@lru_cache(maxsize=4)
def _stylesheet(path: Path, mtime_ns: int, size: int, version: str) -> Stylesheet:
    body = versioned_css(path.read_text(encoding="utf-8"), version).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()[:32]
    return Stylesheet(body=body, gzipped=gzip.compress(body, compresslevel=9, mtime=0), etag=f'"{digest}"')


def _etag_matches(request: Request, etag: str) -> bool:
    header = request.headers.get("if-none-match")
    if not header:
        return False
    return header.strip() == "*" or etag in (tag.strip().removeprefix("W/") for tag in header.split(","))


def omakase_asset_response(asset_path: str, file: Path, request: Request) -> Response | None:
    """The response for an Omakase stylesheet or font, or None for any other file.

    ``asset_path`` is the path under ``/ui-assets/``; ``file`` the checked file it names.
    """
    if asset_path != CSS_PATH and not asset_path.startswith(FONTS_PREFIX):
        return None
    from act_ci.spa import accepts_gzip  # spa imports ui_routes, which imports this module

    version = omakase_version()
    current = request.query_params.get("v") == version
    cache_control = IMMUTABLE if current else REVALIDATE
    if asset_path != CSS_PATH:
        return FileResponse(file, headers={"Cache-Control": cache_control})

    stat = file.stat()
    sheet = _stylesheet(file, stat.st_mtime_ns, stat.st_size, version)
    headers = {"Cache-Control": cache_control, "ETag": sheet.etag, "Vary": "Accept-Encoding"}
    if _etag_matches(request, sheet.etag):
        return Response(status_code=304, headers=headers)
    if accepts_gzip(request.headers.get("accept-encoding")):
        headers["Content-Encoding"] = "gzip"
        return Response(sheet.gzipped, media_type="text/css; charset=utf-8", headers=headers)
    return Response(sheet.body, media_type="text/css; charset=utf-8", headers=headers)
