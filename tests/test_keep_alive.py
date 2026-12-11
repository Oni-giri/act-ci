"""The server keeps idle connections open longer than the app waits between polls (ACT-51).

WebKit (Safari, and Playwright's WebKit) doesn't retry a request it sent on a kept-alive
connection the server was closing at that moment: the request fails ("Load failed",
"Connection terminated unexpectedly"). With uvicorn's default of 5 s, the runs list, which polls
every 5 s while runs are active, sent its requests right at that edge, and a failed poll shows
"Couldn't refresh: can't reach Act-CI". Chromium and Firefox retry such requests themselves.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from act_ci import cli
from act_ci.config import Settings

ROOT = Path(__file__).resolve().parent.parent
POLL_CONSTANT = re.compile(r"export const (\w*(?:POLL|BACKOFF)\w*_MS) = ([\d_]+);")


def _poll_intervals_ms() -> dict[str, int]:
    found: dict[str, int] = {}
    for path in (ROOT / "frontend" / "src").rglob("*.ts"):
        for name, value in POLL_CONSTANT.findall(path.read_text(encoding="utf-8")):
            found[name] = int(value.replace("_", ""))
    return found


def test_idle_connections_outlive_every_poll_interval() -> None:
    intervals = _poll_intervals_ms()
    assert {"RUNS_ACTIVE_POLL_MS", "SHELL_POLL_MS", "MAX_POLL_BACKOFF_MS"} <= set(intervals)
    # Twice the longest wait, so a poll never lands near the server's close.
    assert cli.KEEP_ALIVE_SECONDS * 1000 >= 2 * max(intervals.values()), intervals


def test_the_server_is_started_with_it(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    options: dict[str, Any] = {}
    monkeypatch.setattr(cli, "load_settings", lambda: test_settings)
    monkeypatch.setattr(cli.sys, "setswitchinterval", lambda _seconds: None)
    monkeypatch.setattr(cli.uvicorn, "run", lambda _app, **kwargs: options.update(kwargs))
    cli.main()
    assert options["timeout_keep_alive"] == cli.KEEP_ALIVE_SECONDS


def test_the_browser_tests_and_the_bench_use_the_same() -> None:
    for path in ("tests/browser/conftest.py", "scripts/ui_bench/server.py"):
        assert "timeout_keep_alive=KEEP_ALIVE_SECONDS" in (ROOT / path).read_text(encoding="utf-8"), path
