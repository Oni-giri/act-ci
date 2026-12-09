"""CLI entrypoint for running Act-CI."""

from __future__ import annotations

import logging
import sys

import uvicorn

from act_ci.config import load_settings
from act_ci.log_reads import THREAD_SWITCH_SECONDS


BACKUP_COMMANDS = ("backup", "restore")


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
    )


if __name__ == "__main__":
    main()
