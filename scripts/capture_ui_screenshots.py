#!/usr/bin/env python3
"""Screenshot every page of the web interface (the React app), for a visual check.

Every page URL (``SPA_PAGE_PATTERNS``), plus the login page, the "Page not found" page, a running
run with live logs and the Repositories edit form, at 1440 px and 390 px wide, in light and dark.
Writes the PNGs and ``summary.html`` (a grid of every shot, with problems found: sideways scroll,
browser console errors) to ``--out``.

Safe to run anywhere: Act-CI runs inside this process with temporary data and the UI speed
harness's realistic test data (``scripts/ui_bench/seed.py``), on a free 127.0.0.1 port, with the
runner off and Docker pointed at a socket that doesn't exist. Needs Playwright with Chromium and a
React build (``frontend/dist``, or ``--build``):

    unset DOCKER_HOST
    PYTHONPATH=src:. python scripts/capture_ui_screenshots.py --out /tmp/actci-ui-screenshots
"""

from __future__ import annotations

import argparse
import dataclasses
import html
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import Page, sync_playwright  # noqa: E402

from act_ci.app import create_app  # noqa: E402
from act_ci.spa import SPA_PAGE_PATTERNS  # noqa: E402
from scripts.ui_bench.seed import seed  # noqa: E402
from scripts.ui_bench.server import BenchServer, bench_settings, find_build, serve_build  # noqa: E402

PASSWORD = "screenshot-password-0123456789"
VIEWPORTS = {"desktop": {"width": 1440, "height": 1000}, "phone": {"width": 390, "height": 844}}
THEMES = ("light", "dark")
# Pages with a URL pattern, by slug.
PAGE_SLUGS = {
    "/": "home",
    "/runs": "runs",
    "/runs/{run_id}": "run",
    "/repos": "repos",
    "/repos/{repo_id}/limits": "repo-limits",
    "/repos/{repo_id}/schedules": "repo-schedules",
    "/impact": "impact",
    "/tokens": "tokens",
    "/github": "github",
    "/activity": "activity",
    "/backup": "backup",
}
# Measures the page after it settles: sideways scroll and how much the app drew.
_LAYOUT_JS = """() => ({
  scrollWidth: document.documentElement.scrollWidth,
  innerWidth: window.innerWidth,
  rootChildren: document.getElementById("root") ? document.getElementById("root").childElementCount : -1,
  text: (document.body.innerText || "").trim().length,
  theme: document.documentElement.getAttribute("data-theme"),
})"""


def page_list(ids: dict[str, str]) -> list[tuple[str, str]]:
    """(slug, URL) for every shot. Fails when a page URL has no slug, so new pages get shots."""
    missing = [p for p in SPA_PAGE_PATTERNS if p not in PAGE_SLUGS]
    if missing:
        raise SystemExit(f"Add a slug for these page URLs: {missing}")
    pages = [
        (PAGE_SLUGS[p], p.format(run_id=ids["featured_run"], repo_id=ids["repo_id"]))
        for p in SPA_PAGE_PATTERNS
    ]
    return pages + [
        ("run-live", f"/runs/{ids['live_run']}"),
        ("repos-edit", f"/repos?edit={ids['repo_id']}"),
        ("not-found", "/no-such-page"),
    ]


def _sign_in(page: Page, base: str) -> None:
    page.goto(f"{base}/login", wait_until="load")
    page.fill("#admin-password", PASSWORD)
    with page.expect_navigation():
        page.click("button[type=submit]")


def _shot(page: Page, url: str, path: Path) -> dict:
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    response = page.goto(url, wait_until="load")
    try:
        page.wait_for_selector("#root > *", timeout=10_000)
    except Exception:  # noqa: BLE001  (the login page has no #root)
        pass
    page.wait_for_timeout(1200)  # data requests and fonts
    layout = page.evaluate(_LAYOUT_JS)
    page.screenshot(path=str(path), full_page=True)
    problems = []
    if layout["scrollWidth"] > layout["innerWidth"]:
        problems.append(f"sideways scroll ({layout['scrollWidth']} px wide in {layout['innerWidth']})")
    if layout["text"] < 40:
        problems.append("nearly empty page")
    if response is not None and response.status == 404:
        # The "Page not found" page itself comes with a 404, which Chromium logs.
        errors = [e for e in errors if "status of 404" not in e]
    problems += [f"console: {e[:200]}" for e in errors]
    return {"status": response.status if response else None, "layout": layout, "problems": problems}


def write_summary(out: Path, shots: list[dict]) -> Path:
    """A plain HTML grid: one row per page, one column per viewport and theme."""
    columns = [(v, t) for v in VIEWPORTS for t in THEMES]
    rows = []
    for slug in dict.fromkeys(s["slug"] for s in shots):
        cells = []
        for viewport, theme in columns:
            shot = next(s for s in shots if s["slug"] == slug and s["viewport"] == viewport and s["theme"] == theme)
            notes = "".join(f"<li>{html.escape(p)}</li>" for p in shot["problems"])
            cells.append(
                f'<td><a href="{shot["file"]}"><img src="{shot["file"]}" loading="lazy" alt=""></a>'
                f'<div class="meta">{shot["status"]}{f"<ul>{notes}</ul>" if notes else ""}</div></td>'
            )
        url = next(s["url"] for s in shots if s["slug"] == slug)
        rows.append(f"<tr><th>{html.escape(slug)}<br><code>{html.escape(url)}</code></th>{''.join(cells)}</tr>")
    head = "".join(f"<th>{v} {t}</th>" for v, t in columns)
    problems = sum(1 for s in shots if s["problems"])
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Act-CI screenshots</title>
<style>
body {{ font: 14px system-ui, sans-serif; margin: 16px; }}
table {{ border-collapse: collapse; }}
th, td {{ border: 1px solid #ccc; padding: 6px; vertical-align: top; text-align: left; }}
img {{ width: 260px; max-height: 420px; object-fit: cover; object-position: top; display: block; }}
.meta {{ font-size: 12px; color: #555; max-width: 260px; }}
.meta ul {{ color: #b00; margin: 4px 0; padding-left: 16px; }}
</style></head><body>
<h1>Act-CI screenshots</h1>
<p>{len(shots)} shots; {problems} with problems. Click a shot for full size.</p>
<table><tr><th>Page</th>{head}</tr>
{chr(10).join(rows)}
</table></body></html>
"""
    path = out / "summary.html"
    path.write_text(page, encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path("/tmp/actci-ui-screenshots"))
    parser.add_argument("--build", type=Path, help="React build folder (default: static/app, else frontend/dist)")
    args = parser.parse_args(argv)
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="act-ci-shots-") as td:
        settings = dataclasses.replace(bench_settings(Path(td) / "data"), admin_password_env=PASSWORD)
        app = create_app(settings)
        build_id = serve_build(app, find_build(args.build))
        seeded = seed(app)
        server = BenchServer(app)
        server.start()
        base = server.base_url
        shots: list[dict] = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                for viewport, size in VIEWPORTS.items():
                    for theme in THEMES:
                        context = browser.new_context(viewport=size)
                        context.add_init_script(f"localStorage.setItem('om-theme', {json.dumps(theme)})")
                        page = context.new_page()
                        name = f"login-{viewport}-{theme}.png"
                        info = _shot(page, f"{base}/login", out / name)
                        shots.append({"slug": "login", "url": "/login", "viewport": viewport, "theme": theme,
                                      "file": name, **info})
                        _sign_in(page, base)
                        for slug, url in page_list(seeded.ids):
                            page = context.new_page()
                            name = f"{slug}-{viewport}-{theme}.png"
                            info = _shot(page, base + url, out / name)
                            page.close()
                            shots.append({"slug": slug, "url": url, "viewport": viewport, "theme": theme,
                                          "file": name, **info})
                            print(f"{name}: {info['status']} {'; '.join(info['problems'])}", flush=True)
                        context.close()
                browser.close()
        finally:
            server.stop()
    summary = write_summary(out, shots)
    (out / "shots.json").write_text(json.dumps({"build_id": build_id, "shots": shots}, indent=1), encoding="utf-8")
    print(f"Wrote {len(shots)} screenshots and {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
