"""Measure the React admin UI's speed in a real browser, against the Jinja baseline.
See scripts/ui_bench/README.md.

    PYTHONPATH=src python -m scripts.ui_bench --out /tmp/ui-bench
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .baseline import BASELINE_FILE, comparison_markdown, compare, load_baseline
from .child import DEFAULT_APP_FACTORY
from .pages import PAGES_DIR, load_pages
from .stats import markdown_report, summarize_samples

BROWSER_MEASURES = ("first_load", "navigate", "revisit", "back", "live")
ALL_MEASURES = (*BROWSER_MEASURES, "rss")


def _csv(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m scripts.ui_bench", description=__doc__.splitlines()[0])
    p.add_argument("--ui", default="react", help="page definition file in pages/ (default: react)")
    p.add_argument("--pages-file", type=Path, help="page definition file (overrides --ui)")
    p.add_argument("--pages", default="all", help="comma-separated page names, or 'all'")
    p.add_argument("--measures", default="all",
                   help=f"comma-separated, from {','.join(ALL_MEASURES)}; or 'all'")
    p.add_argument("--iterations", type=int, default=20, help="counted samples per page and measure")
    p.add_argument("--warmup", type=int, default=2, help="uncounted samples before each series")
    p.add_argument("--runs", type=int, default=200, help="runs in the test data")
    p.add_argument("--state", choices=("active", "idle"), default="active",
                   help="active: the two running runs keep growing; idle: nothing changes")
    p.add_argument("--grow-chars", type=int, default=1024, help="log characters added per growth tick")
    p.add_argument("--grow-interval", type=float, default=1.5, help="seconds between growth ticks")
    p.add_argument("--out", type=Path, help="results folder (default: a new folder in the temp dir)")
    p.add_argument("--label", default="", help="free text saved with the results")
    p.add_argument("--app-factory", default=DEFAULT_APP_FACTORY,
                   help="module:callable (or path/to/file.py:callable) that takes Settings and returns "
                        f"the app, called in the server process (default: {DEFAULT_APP_FACTORY})")
    p.add_argument("--build", type=Path,
                   help="React build folder (default: the package's static/app, else frontend/dist)")
    p.add_argument("--baseline", default=str(BASELINE_FILE),
                   help="Jinja baseline to compare with, or 'none' (default: baseline/jinja.json)")
    args = p.parse_args(argv)
    pages_file = args.pages_file or PAGES_DIR / f"{args.ui}.json"
    if not pages_file.is_file():
        p.error(f"no page definition file {pages_file}")
    args.baseline = None if args.baseline == "none" else Path(args.baseline)
    args.measures = list(ALL_MEASURES) if args.measures == "all" else _csv(args.measures)
    unknown = set(args.measures) - set(ALL_MEASURES)
    if unknown:
        p.error(f"unknown measures: {sorted(unknown)}")
    if args.iterations < 1 or args.warmup < 0:
        p.error("--iterations must be at least 1 and --warmup at least 0")
    return args


def _uptime() -> str:
    try:
        return subprocess.run(["uptime"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _load() -> list[float]:
    return [round(x, 2) for x in os.getloadavg()]


def _commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5,
            cwd=Path(__file__).resolve().parent,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _get(port: int, path: str) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


RSS_METHOD = ("Act-CI runs in its own Python process, started fresh for the run; idle RSS is that "
              "process's VmRSS, after it collects garbage and trims its heap on request")


def poll_patterns(pages_file: Path) -> list[str]:
    """Every page's live-update request regexes (read before the data, so unfilled)."""
    data = json.loads(pages_file.read_text(encoding="utf-8"))
    return sorted({rx for raw in data["pages"] for rx in raw.get("poll", [])})


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from .process import ServerProcess
    from .seed import LIVE_STEP_MAX_CHARS
    from .server import check_build, find_build, idle_rss

    out = args.out or Path(tempfile.gettempdir()) / "act-ci-ui-bench" / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    pages_file = args.pages_file or PAGES_DIR / f"{args.ui}.json"
    started = time.monotonic()
    env: dict[str, Any] = {
        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "commit": _commit(),
        "python": platform.python_version(),
        "cpus": os.cpu_count(),
        "load_before": _load(),
        "uptime_before": _uptime(),
        "app_factory": args.app_factory,
        "server_process": RSS_METHOD,
    }
    result: dict[str, Any] = {
        "ui": None, "state": args.state, "label": args.label, "iterations": args.iterations,
        "warmup": args.warmup, "pages_file": str(pages_file), "environment": env, "measures": {},
        "growth": (f"{args.grow_chars} chars every {args.grow_interval} s" if args.state == "active" else "off"),
        "cache_state": {
            "first_load": "empty (new browser profile per sample)",
            "navigate": "empty (new browser profile per sample; start page loaded first)",
            "revisit": "warm (one profile; page visited before)",
            "back": "warm (one profile; browser history back)",
            "live": "warm (one profile, page open)",
        },
    }

    # Checked here, so a missing or damaged build stops the harness with a clear message.
    build = find_build(args.build)
    env["build_id"] = check_build(build)
    # The live-update polls are the only requests whose server timings the measures read.
    server = ServerProcess(app_factory=args.app_factory, build=build, runs=args.runs,
                           grow_chars=args.grow_chars, grow_interval=args.grow_interval,
                           keep=poll_patterns(pages_file))
    bench = None
    try:
        result["seed"] = {"counts": server.counts, "seconds": server.seed_seconds}
        print(f"Seeded {server.counts} in {server.seed_seconds} s (server pid {server.pid})", flush=True)

        ui, pages = load_pages(pages_file, server.ids)
        result["ui"] = ui
        wanted = [p.name for p in pages] if args.pages == "all" else _csv(args.pages)
        missing = set(wanted) - {p.name for p in pages}
        if missing:
            raise SystemExit(f"Unknown pages: {sorted(missing)}")
        selected = [p for p in pages if p.name in wanted]

        # Every page once, so templates and caches are warm and the URLs are known to work.
        for p in pages:
            status = _get(server.port, p.url)
            if status != 200:
                raise SystemExit(f"{p.name}: GET {p.url} returned {status}")
        if "rss" in args.measures:
            print("Measuring idle memory (before the browser)", flush=True)
            result["measures"]["rss"] = {"before_browser": idle_rss(server.pid, server.collect)}
        if args.state == "active":
            server.grower_start()

        browser_measures = [m for m in args.measures if m in BROWSER_MEASURES]
        if browser_measures:
            from .browser import Bench

            bench = Bench(server.base_url, pages)
            env["browser"] = f"Chromium {bench.browser_version}"
            try:
                from importlib.metadata import version

                env["playwright"] = version("playwright")
            except Exception:  # noqa: BLE001
                env["playwright"] = "?"
        for measure in browser_measures:
            result["measures"][measure] = {}
            for page in selected:
                if measure == "live" and not page.poll:
                    continue
                load = _load()
                t0 = time.monotonic()
                extra: dict[str, Any] = {}
                if measure == "live":
                    live_step = next(s for s in server.live_steps if s.run_id in page.url)
                    # Close to 2 MiB, leaving room to grow during the measure.
                    room = (args.iterations + args.warmup + 20) * args.grow_chars
                    server.top_up(live_step, LIVE_STEP_MAX_CHARS - room)
                    extra["step_chars_before"] = server.step_chars(live_step)
                    samples = bench.live(page, args.iterations, args.warmup, server.timing,
                                         interval_hint=max(args.grow_interval, 1.5))
                    extra["step_chars_after"] = server.step_chars(live_step)
                else:
                    samples = getattr(bench, measure)(page, args.iterations, args.warmup)
                result["measures"][measure][page.name] = {
                    "url": page.url,
                    "load_avg": load,
                    "seconds": round(time.monotonic() - t0, 1),
                    "summary": summarize_samples(samples),
                    "samples": samples,
                    **extra,
                }
                s = result["measures"][measure][page.name]["summary"]
                key = "body_bytes" if measure == "live" else "paint_ms"
                print(f"{measure:10} {page.name:15} {key} median {s[key]['median']} p95 {s[key]['p95']}"
                      f"  (load {load[0]})", flush=True)
    finally:
        if bench is not None:
            env["blocked_hosts"] = sorted(bench.blocked_hosts)
            bench.close()
        try:
            server.grower_stop()
            if "rss" in args.measures and "seed" in result:
                print("Measuring idle memory (after the browser)", flush=True)
                result["measures"].setdefault("rss", {})["after_browser"] = idle_rss(server.pid, server.collect)
        finally:
            server.stop()

    result["growth_appended_chars"] = server.appended_chars
    env["load_after"] = _load()
    env["uptime_after"] = _uptime()
    result["duration_s"] = round(time.monotonic() - started, 1)
    report = markdown_report(result)
    if args.baseline is not None:
        baseline = load_baseline(args.baseline)
        run_name, checks = compare(result, baseline)
        result["baseline"] = {"file": str(args.baseline), "run": run_name,
                              "failed": [f"{c.measure} {c.page}" for c in checks if c.ok is False]}
        report += "\n" + comparison_markdown(result, baseline)
        print(f"Against the Jinja baseline ({run_name}): {len(result['baseline']['failed'])} gate(s) failed")
    (out / "results.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    (out / "summary.md").write_text(report, encoding="utf-8")
    print(f"Wrote {out / 'results.json'} and {out / 'summary.md'} in {result['duration_s']:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
