"""The Act-CI server process of the harness. Started by ``ServerProcess`` (process.py), never by hand.

A fresh interpreter, so the server's memory holds Act-CI (and uvicorn, the seed data code and the
log grower) but not Playwright or the harness's records. It builds the app with ``--app-factory``,
seeds it, serves it on a free 127.0.0.1 port, and then answers commands: one JSON object per line
on stdin, one JSON reply per line on stdout. Anything else the process prints goes to stderr.
It exits on ``stop`` or when stdin closes (the harness went away).
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Callable

DEFAULT_APP_FACTORY = "act_ci.app:create_app"


def load_factory(spec: str) -> Callable[[Any], Any]:
    """``module:callable``, or ``path/to/file.py:callable``."""
    target, sep, name = spec.rpartition(":")
    if not sep or not target or not name:
        raise ValueError(f"app factory must be module:callable, not {spec!r}")
    if target.endswith(".py"):
        mod_spec = importlib.util.spec_from_file_location(f"ui_bench_factory_{Path(target).stem}", target)
        if mod_spec is None or mod_spec.loader is None:
            raise ValueError(f"can't load {target}")
        module = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(module)
    else:
        module = importlib.import_module(target)
    return getattr(module, name)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m scripts.ui_bench.child")
    p.add_argument("--app-factory", default=DEFAULT_APP_FACTORY)
    p.add_argument("--runs", type=int, required=True)
    p.add_argument("--grow-chars", type=int, required=True)
    p.add_argument("--grow-interval", type=float, required=True)
    p.add_argument("--keep", default="[]", help="JSON list of path regexes whose timings are kept")
    return p.parse_args(argv)


def serve(args: argparse.Namespace, ctl_in: Any, ctl_out: Any) -> None:
    from .seed import LogGrower, seed, step_chars
    from .server import BenchServer, bench_settings, collect_garbage

    def reply(**data: Any) -> None:
        ctl_out.write(json.dumps({"ok": True, **data}) + "\n")
        ctl_out.flush()

    with tempfile.TemporaryDirectory(prefix="act-ci-ui-bench-") as td:
        app = load_factory(args.app_factory)(bench_settings(Path(td) / "data"))
        t_seed = time.monotonic()
        seeded = seed(app, runs=args.runs)
        seed_seconds = round(time.monotonic() - t_seed, 1)
        server = BenchServer(app, keep=json.loads(args.keep))
        server.start()
        steps = seeded.live_steps
        grower = LogGrower(app.state.db, steps, chunk_chars=args.grow_chars, interval=args.grow_interval)
        reply(port=server.port, pid=os.getpid(), ids=seeded.ids, counts=seeded.counts,
              seed_seconds=seed_seconds, live_steps=[dataclasses.asdict(s) for s in steps])
        try:
            for line in ctl_in:
                if not line.strip():
                    continue
                msg = json.loads(line)
                cmd = msg["cmd"]
                try:
                    if cmd == "collect":
                        reply(malloc_trim=collect_garbage())
                    elif cmd == "now":
                        reply(now=server.timing.now())
                    elif cmd == "timings":
                        found = server.timing.matching(msg["patterns"], msg.get("since", 0.0))
                        reply(records=[dataclasses.asdict(r) for r in found])
                    elif cmd == "grower_start":
                        grower.start()
                        reply()
                    elif cmd == "grower_stop":
                        grower.stop()
                        reply(appended_chars=grower.appended_chars)
                    elif cmd == "top_up":
                        grower.top_up(steps[msg["step"]], msg["target_chars"])
                        reply()
                    elif cmd == "step_chars":
                        reply(chars=step_chars(app.state.db, steps[msg["step"]]))
                    elif cmd == "stop":
                        break
                    else:
                        raise ValueError(f"unknown command {cmd!r}")
                except Exception as exc:  # noqa: BLE001 - reported to the harness, which raises it
                    ctl_out.write(json.dumps({"ok": False, "error": f"{cmd}: {exc!r}"}) + "\n")
                    ctl_out.flush()
                    traceback.print_exc()
        finally:
            grower.stop()
            server.stop()
    reply(stopped=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Replies get their own copy of stdout; everything else printed goes to stderr.
    ctl_out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    try:
        serve(args, sys.stdin, ctl_out)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        ctl_out.write(json.dumps({"ok": False, "error": f"start: {exc!r}"}) + "\n")
        ctl_out.flush()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
