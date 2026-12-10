"""The harness's Act-CI processes. Started by ``ServerProcess`` (process.py), never by hand.

Each is a fresh interpreter that builds the app with ``--app-factory`` on ``--data-dir``:

- ``--seed-only``: seeds the data, prints the result as one JSON line on stdout and exits, so
  seeding leaves nothing behind in the server's memory.
- otherwise: the server. It serves the seeded data on a free 127.0.0.1 port, runs the log growth,
  and answers commands: one JSON object per line on stdin, one JSON reply per line on stdout.
  It exits on ``stop`` or when stdin closes (the harness went away).

Anything else these processes print goes to stderr.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import importlib.util
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable, TextIO

DEFAULT_APP_FACTORY = "act_ci.app:create_app"


def load_factory(spec: str) -> Callable[[Any], Any]:
    """``module:callable``, or ``path/to/file.py:callable``."""
    target, sep, name = spec.rpartition(":")
    if not sep or not target or not name:
        raise ValueError(f"app factory must be module:callable, not {spec!r}")
    if target.endswith(".py"):
        mod_name = f"ui_bench_factory_{Path(target).stem}"
        mod_spec = importlib.util.spec_from_file_location(mod_name, target)
        if mod_spec is None or mod_spec.loader is None:
            raise ValueError(f"can't load {target}")
        module = importlib.util.module_from_spec(mod_spec)
        sys.modules[mod_name] = module
        mod_spec.loader.exec_module(module)
    else:
        module = importlib.import_module(target)
    return getattr(module, name)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m scripts.ui_bench.child")
    p.add_argument("--app-factory", default=DEFAULT_APP_FACTORY)
    p.add_argument("--data-dir", type=Path, required=True)
    p.add_argument("--seed-only", action="store_true")
    p.add_argument("--runs", type=int, default=200, help="with --seed-only")
    p.add_argument("--seed-result", type=Path, help="the --seed-only output (server)")
    p.add_argument("--grow-chars", type=int, default=1024)
    p.add_argument("--grow-interval", type=float, default=1.5)
    p.add_argument("--keep", default="[]", help="JSON list of path regexes whose timings are kept")
    p.add_argument("--build", type=Path, help="the React build folder to serve (server)")
    return p.parse_args(argv)


class Control:
    def __init__(self, out: TextIO) -> None:
        self.out = out

    def send(self, data: dict[str, Any]) -> None:
        try:
            self.out.write(json.dumps(data) + "\n")
            self.out.flush()
        except BrokenPipeError:  # the harness went away
            pass

    def reply(self, **data: Any) -> None:
        self.send({"ok": True, **data})

    def error(self, message: str) -> None:
        self.send({"ok": False, "error": message})


def seed_only(args: argparse.Namespace, ctl: Control) -> None:
    from .seed import seed
    from .server import bench_settings

    app = load_factory(args.app_factory)(bench_settings(args.data_dir))
    t_seed = time.monotonic()
    seeded = seed(app, runs=args.runs)
    ctl.reply(ids=seeded.ids, counts=seeded.counts, seed_seconds=round(time.monotonic() - t_seed, 1),
              live_steps=[dataclasses.asdict(s) for s in seeded.live_steps])


def serve(args: argparse.Namespace, ctl_in: TextIO, ctl: Control) -> None:
    from .seed import LiveStep, LogGrower, step_chars
    from .server import BenchServer, bench_settings, collect_garbage, serve_build

    seeded = json.loads(args.seed_result.read_text(encoding="utf-8"))
    steps = [LiveStep(**s) for s in seeded["live_steps"]]
    app = load_factory(args.app_factory)(bench_settings(args.data_dir))
    if args.build is not None:
        serve_build(app, args.build)
    server = BenchServer(app, keep=json.loads(args.keep))
    grower = LogGrower(app.state.db, steps, chunk_chars=args.grow_chars, interval=args.grow_interval)
    try:
        server.start()
        ctl.reply(port=server.port, pid=os.getpid())
        for line in ctl_in:
            if not line.strip():
                continue
            cmd = "?"
            try:
                msg = json.loads(line)
                cmd = msg["cmd"]
                if cmd == "collect":
                    ctl.reply(malloc_trim=collect_garbage())
                elif cmd == "now":
                    ctl.reply(now=server.timing.now())
                elif cmd == "timings":
                    found = server.timing.matching(msg["patterns"], msg.get("since", 0.0))
                    ctl.reply(records=[dataclasses.asdict(r) for r in found])
                elif cmd == "grower_start":
                    grower.start()
                    ctl.reply()
                elif cmd == "grower_stop":
                    grower.stop()
                    ctl.reply(appended_chars=grower.appended_chars)
                elif cmd == "top_up":
                    grower.top_up(steps[msg["step"]], msg["target_chars"])
                    ctl.reply()
                elif cmd == "step_chars":
                    ctl.reply(chars=step_chars(app.state.db, steps[msg["step"]]))
                elif cmd == "stop":
                    break
                else:
                    raise ValueError(f"unknown command {cmd!r}")
            except Exception as exc:  # noqa: BLE001 - reported to the harness, which raises it
                traceback.print_exc()
                ctl.error(f"{cmd}: {exc!r}")
    finally:
        grower.stop()
        server.stop()
    ctl.reply(stopped=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Replies get their own copy of stdout; everything else printed goes to stderr.
    ctl = Control(os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8"))
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    try:
        if args.seed_only:
            seed_only(args, ctl)
        else:
            serve(args, sys.stdin, ctl)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        ctl.error(f"start: {exc!r}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
