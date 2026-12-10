"""The Jinja baseline (``baseline/jinja.json``) and the quality gates React's numbers must pass.

The Jinja pages are gone, so their numbers can't be measured again: the file keeps the summaries
of the ACT-44 runs. A React run is compared with the baseline run of the same state (``active``
or ``idle``), page by page, on the painted times. The gates are the plan's:

- first load (empty cache): median no slower than Jinja's median;
- page not yet visited: 95th percentile under 200 ms;
- page already visited: 95th percentile under 50 ms;
- live update: under 10 KiB per poll (95th percentile);
- idle memory: within 10 MiB of Jinja's.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASELINE_FILE = Path(__file__).parent / "baseline" / "jinja.json"

NAVIGATE_P95_MS = 200.0
REVISIT_P95_MS = 50.0
LIVE_P95_BYTES = 10 * 1024
RSS_MARGIN_MIB = 10.0


@dataclass
class Check:
    measure: str
    page: str  # or the memory sample's name
    jinja: str  # Jinja's numbers, as shown
    react: str
    gate: str  # what must hold; empty when there's no gate
    ok: bool | None  # None: no gate, or a number is missing


def load_baseline(path: Path = BASELINE_FILE) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not data.get("runs") or not data.get("pages"):
        raise ValueError(f"{path}: not a baseline file (needs 'pages' and 'runs')")
    return data


def baseline_run(baseline: dict[str, Any], state: str) -> tuple[str, dict[str, Any]]:
    """The first baseline run measured in ``state``."""
    for name, run in baseline["runs"].items():
        if run["state"] == state:
            return name, run
    raise ValueError(f"The baseline has no {state!r} run")


def _stat(entry: dict[str, Any] | None, key: str, stat: str) -> float | None:
    if not entry:
        return None
    value = entry.get("summary", {}).get(key, {}).get(stat)
    return None if value is None else float(value)


def _pair(entry: dict[str, Any] | None, key: str) -> str:
    med, p95 = _stat(entry, key, "median"), _stat(entry, key, "p95")
    if med is None or p95 is None:
        return "–"
    if key == "body_bytes":
        return f"{med / 1024:,.1f} / {p95 / 1024:,.1f} KiB"
    return f"{med:.0f} / {p95:.0f}"


def compare(result: dict[str, Any], baseline: dict[str, Any]) -> tuple[str, list[Check]]:
    """Every page and measure in ``result`` next to Jinja's, with its gate. Returns the baseline
    run's name and the checks."""
    name, run = baseline_run(baseline, result["state"])
    old = run["measures"]
    checks: list[Check] = []
    for measure in ("first_load", "navigate", "revisit", "back"):
        for page, entry in result["measures"].get(measure, {}).items():
            before = old.get(measure, {}).get(page)
            react_med = _stat(entry, "paint_ms", "median")
            react_p95 = _stat(entry, "paint_ms", "p95")
            gate, ok = "", None
            if measure == "first_load":
                jinja_med = _stat(before, "paint_ms", "median")
                gate = "median ≤ Jinja's median"
                if react_med is not None and jinja_med is not None:
                    ok = react_med <= jinja_med
            elif measure == "navigate":
                gate = f"p95 < {NAVIGATE_P95_MS:.0f} ms"
                ok = None if react_p95 is None else react_p95 < NAVIGATE_P95_MS
            elif measure == "revisit":
                gate = f"p95 < {REVISIT_P95_MS:.0f} ms"
                ok = None if react_p95 is None else react_p95 < REVISIT_P95_MS
            checks.append(Check(measure, page, _pair(before, "paint_ms"), _pair(entry, "paint_ms"), gate, ok))
    for page, entry in result["measures"].get("live", {}).items():
        before = old.get("live", {}).get(page)
        p95 = _stat(entry, "body_bytes", "p95")
        checks.append(Check(
            "live", page, _pair(before, "body_bytes"), _pair(entry, "body_bytes"),
            f"p95 < {LIVE_P95_BYTES // 1024} KiB", None if p95 is None else p95 < LIVE_P95_BYTES,
        ))
        checks.append(Check(
            "live server ms", page, _pair(before, "server_ms"), _pair(entry, "server_ms"), "", None
        ))
    for when, entry in result["measures"].get("rss", {}).items():
        jinja = old.get("rss", {}).get(when, {}).get("rss_mib_median")
        react = entry.get("rss_mib_median")
        ok = None if jinja is None or react is None else react <= jinja + RSS_MARGIN_MIB
        checks.append(Check(
            "rss", when, "–" if jinja is None else f"{jinja} MiB", "–" if react is None else f"{react} MiB",
            f"≤ Jinja + {RSS_MARGIN_MIB:.0f} MiB", ok,
        ))
    return name, checks


def comparison_markdown(result: dict[str, Any], baseline: dict[str, Any]) -> str:
    name, checks = compare(result, baseline)
    failed = [c for c in checks if c.ok is False]
    lines = [
        f"## Compared with the Jinja baseline (run `{name}`)",
        "",
        "Painted times in ms, median / 95th percentile. Live: response size per poll.",
        "",
        f"**{len(failed)} gate(s) failed.**" if failed else "**Every gate passed.**",
        "",
        "| Measure | Page | Jinja | React | Gate | Result |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for c in checks:
        verdict = {True: "ok", False: "**FAIL**", None: ""}[c.ok]
        lines.append(f"| {c.measure} | {c.page} | {c.jinja} | {c.react} | {c.gate} | {verdict} |")
    lines.append("")
    return "\n".join(lines)
