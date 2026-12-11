"""Summaries (median, 95th percentile) and the markdown report."""

from __future__ import annotations

import math
import statistics
from typing import Any


def percentile(values: list[float], q: float) -> float:
    """Linear interpolation between closest ranks (the same as numpy's default)."""
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def summarize(values: list[float]) -> dict[str, float | int]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"n": 0}
    return {
        "n": len(vals),
        "median": round(statistics.median(vals), 2),
        "p95": round(percentile(vals, 95), 2),
        "min": round(min(vals), 2),
        "max": round(max(vals), 2),
        "mean": round(statistics.fmean(vals), 2),
    }


def summarize_samples(samples: list[dict[str, Any]]) -> dict[str, dict[str, float | int]]:
    """Summarize every numeric field found in a list of sample dicts."""
    keys: list[str] = []
    for s in samples:
        for k, v in s.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in keys:
                keys.append(k)
    return {k: summarize([s[k] for s in samples if isinstance(s.get(k), (int, float))]) for k in keys}


def _ms(summary: dict[str, Any], key: str, stat: str) -> str:
    v = summary.get(key, {}).get(stat)
    return "–" if v is None else f"{v:.0f}"


def _kib(v: float | None) -> str:
    return "–" if v is None else f"{v / 1024:,.1f}"


MEASURE_TITLES = {
    "first_load": "First load, empty cache (navigation start to content)",
    "navigate": "Page not yet visited: click to content (new browser profile, start page loaded first)",
    "revisit": "Page already visited: click to content (warm cache)",
    "back": "Browser back to a page already visited (warm cache)",
}


def markdown_report(result: dict[str, Any]) -> str:
    env = result["environment"]
    lines = [
        f"# UI speed: {result['ui']} ({result['state']})",
        "",
        f"- Started {env['started_at']}, took {result['duration_s']:.0f} s; commit `{env.get('commit', '?')}`",
        f"- Browser: {env.get('browser', '?')} (Playwright {env.get('playwright', '?')}), headless, 1440x1000",
        f"- Load average before / after: {env['load_before']} / {env.get('load_after', '?')} on {env['cpus']} CPUs",
        *([f"- App: `{env['app_factory']}`, in its own server process"] if env.get("app_factory") else []),
        f"- Iterations per measure: {result['iterations']} (plus {result['warmup']} warm-up, not counted)",
        f"- Data: {result['seed']['counts'].get('runs')} runs, {result['seed']['counts'].get('repos')} repos; "
        f"state `{result['state']}` (log growth {result['growth']})",
        "",
        "Times in ms: median / 95th percentile. 'Content' is when the page's ready check passes; "
        "'painted' is the next animation frame after that.",
        "",
    ]
    for measure, title in MEASURE_TITLES.items():
        pages = result["measures"].get(measure)
        if not pages:
            continue
        lines += [f"## {title}", "", "| Page | Content | Painted | Extra |", "| --- | --- | --- | --- |"]
        for name, data in pages.items():
            s = data["summary"]
            extra = ""
            if measure == "first_load":
                extra = (
                    f"TTFB {_ms(s, 'ttfb_ms', 'median')}, "
                    f"DOMContentLoaded {_ms(s, 'dcl_ms', 'median')}, "
                    f"{_kib(s.get('transfer_bytes', {}).get('median'))} KiB transferred"
                )
            if measure == "back":
                extra = f"bfcache restores: {sum(1 for x in data['samples'] if x.get('bfcache'))}/{len(data['samples'])}"
            lines.append(
                f"| {name} | {_ms(s, 'ready_ms', 'median')} / {_ms(s, 'ready_ms', 'p95')} "
                f"| {_ms(s, 'paint_ms', 'median')} / {_ms(s, 'paint_ms', 'p95')} | {extra} |"
            )
        lines.append("")
    live = result["measures"].get("live")
    if live:
        lines += [
            "## Live updates on Run details",
            "",
            "| Page | Polls | Response KiB per poll | Server ms per poll | Step size during test |",
            "| --- | --- | --- | --- | --- |",
        ]
        for name, data in live.items():
            s = data["summary"]
            b, t = s.get("body_bytes", {}), s.get("server_ms", {})
            lines.append(
                f"| {name} | {b.get('n', 0)} | {_kib(b.get('median'))} / {_kib(b.get('p95'))} "
                f"| {t.get('median', '–')} / {t.get('p95', '–')} "
                f"| {_kib(data['step_chars_before'])}–{_kib(data['step_chars_after'])} KiB |"
            )
        lines.append("")
    rss = result["measures"].get("rss")
    if rss:
        lines += ["## Act-CI process memory while idle", "", "| When | RSS (MiB, median) |", "| --- | --- |"]
        for when, data in rss.items():
            lines.append(f"| {when} | {data['rss_mib_median']} |")
        lines.append("")
        if env.get("server_process"):
            lines += [f"Measured how: {env['server_process']}.", ""]
    return "\n".join(lines)
