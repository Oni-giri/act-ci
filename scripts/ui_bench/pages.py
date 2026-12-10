"""Page definitions: which URLs to measure, how to reach them by clicking, and when they're ready.

Definitions are data (``pages/<ui>.json``; ``react.json`` is the web interface). The Jinja pages'
numbers are kept in ``baseline/jinja.json`` for comparison. See README.md for the format.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PAGES_DIR = Path(__file__).parent / "pages"
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


@dataclass
class Page:
    name: str
    url: str  # path and query, placeholders filled in
    via: str  # the page to click from
    link: str  # CSS selector of the link to this page, present on ``via`` (and, for sidebar pages, everywhere)
    selectors: list[str]
    texts: list[tuple[str, str]]
    poll: list[str] = field(default_factory=list)  # regexes of live-update request paths
    about: str = ""

    def ready_spec(self) -> dict[str, Any]:
        return {"selectors": self.selectors, "texts": [list(t) for t in self.texts]}


def _fill(value: str, ids: dict[str, str], where: str) -> str:
    def repl(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in ids:
            raise ValueError(f"{where}: unknown placeholder {{{key}}}")
        return ids[key]

    return _PLACEHOLDER.sub(repl, value)


def load_pages(path: Path, ids: dict[str, str]) -> tuple[str, list[Page]]:
    """Read a page definition file and fill in its placeholders. Returns (ui name, pages)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    pages: list[Page] = []
    for raw in data["pages"]:
        name = raw["name"]
        ready = raw.get("ready", {})
        pages.append(
            Page(
                name=name,
                url=_fill(raw["url"], ids, name),
                via=raw["via"],
                link=_fill(raw["link"], ids, name),
                selectors=[_fill(s, ids, name) for s in ready.get("selectors", [])],
                texts=[(_fill(s, ids, name), _fill(t, ids, name)) for s, t in ready.get("text", [])],
                poll=list(raw.get("poll", [])),
                about=raw.get("about", ""),
            )
        )
    names = [p.name for p in pages]
    if len(set(names)) != len(names):
        raise ValueError(f"{path}: duplicate page names")
    urls = [p.url for p in pages]
    if len(set(urls)) != len(urls):
        raise ValueError(f"{path}: two pages have the same URL")
    for p in pages:
        if p.via not in names or p.via == p.name:
            raise ValueError(f"{path}: page {p.name!r} has an invalid 'via' {p.via!r}")
        if not p.selectors and not p.texts:
            raise ValueError(f"{path}: page {p.name!r} has no ready check")
        for rx in p.poll:
            re.compile(rx)
    return data.get("ui", path.stem), pages
