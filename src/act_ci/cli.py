"""CLI entrypoint for running Act-CI."""

from __future__ import annotations

import logging
import sys

import uvicorn

from act_ci.config import load_settings
from act_ci.log_reads import THREAD_SWITCH_SECONDS


BACKUP_COMMANDS = ("backup", "restore")


# How long an idle connection stays open, in seconds: well past the app's longest wait between
# polls (30 s). WebKit doesn't retry a request sent on a connection the server is closing just
# then, and uvicorn's default of 5 s matched the runs list's 5 s poll (tests/test_keep_alive.py).
KEEP_ALIVE_SECONDS = 75


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in BACKUP_COMMANDS:
        # `act-ci backup ...` / `python -m act_ci restore ...` (ACT-40)
        from act_ci.backup import cli_main

        raise SystemExit(cli_main(sys.argv[1:]))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    settings = load_settings()
    sys.setswitchinterval(THREAD_SWITCH_SECONDS)
    uvicorn.run(
        "act_ci.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        # Keep each connection's real address. Otherwise, any client, including a job, could
        # choose its own with X-Forwarded-For. See admin_access.py.
        proxy_headers=False,
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
    )


if __name__ == "__main__":
    main()
