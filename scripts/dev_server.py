#!/usr/bin/env python3
"""Act-CI for frontend development: in-process, on 127.0.0.1, with a little demo data.

The Vite dev server (``npm run dev`` in ``frontend/``) proxies the API, login and downloads here.
Nothing runs workflows: the worker is off and Docker points nowhere, so this never touches your
containers. Data lives in a temporary folder that is deleted on exit.

    python scripts/dev_server.py                 # no password: open from this computer only
    python scripts/dev_server.py --password dev  # with the admin login
    python scripts/dev_server.py --ui-dist frontend/dist
        # also serve a built app at its own page URLs (they replace those Jinja pages here)

See frontend/DEVELOPMENT.md.
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
from pathlib import Path

import uvicorn

from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.models import TriggerRunRequest


def seed(app) -> None:
    svc = app.state.service
    db = app.state.db
    svc.create_repo_admin(
        name="periscope",
        git_url="https://github.com/example/periscope.git",
        credential_type="none",
        secrets_dict={"API_KEY": "demo-secret-value"},
    )
    svc.create_repo_admin(
        name="browser-pier",
        git_url="https://github.com/example/browser-pier.git",
        credential_type="none",
    )
    _, token = svc.create_token(name="dev-agent", role="operator")
    agent = svc.authenticate_bearer(f"Bearer {token}", source="api", attempted_action="seed")

    passed = svc.trigger_run(agent, TriggerRunRequest(repo="periscope", ref="main"))
    db.upsert_step_log(
        passed.id,
        job_id="test",
        job_name="Tests",
        step_id="1",
        step_name="Run tests",
        stage="Main",
        status="passed",
        exit_code=0,
        append_text="collected 24 items\n24 passed in 3.42s\n",
    )
    db.finish_run(passed.id, status="passed", exit_code=0)

    failed = svc.trigger_run(agent, TriggerRunRequest(repo="browser-pier", ref="feat/clipboard"))
    db.upsert_step_log(
        failed.id,
        job_id="lint",
        job_name="Lint and unit tests",
        step_id="1",
        step_name="Run unit tests",
        stage="Main",
        status="failed",
        exit_code=1,
        append_text="AssertionError: expected empty clipboard\n",
    )
    db.finish_run(failed.id, status="failed", exit_code=1, error_message="act exited with code 1")

    svc.trigger_run(agent, TriggerRunRequest(repo="periscope", ref="main"))  # stays queued


def build_pages(dist: Path) -> list[str]:
    """The build's routes as server page patterns: "/runs/:runId" -> "/runs/{runId}"."""
    manifest = json.loads((dist / "build-manifest.json").read_text(encoding="utf-8"))
    return [re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", r"{\1}", route) for route in manifest["routes"]]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8755)
    parser.add_argument("--password", help="turn on the admin login with this password")
    parser.add_argument(
        "--ui-dist",
        type=Path,
        help="a built app to serve (frontend/dist), at the page URLs its manifest lists",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="actci-dev-") as td:
        settings = Settings(
            data_dir=Path(td) / "data",
            host="127.0.0.1",
            port=args.port,
            docker_host="unix:///nonexistent/docker.sock",
            act_binary="act",
            git_binary="git",
            docker_binary="docker",
            master_key_env="dev-server-master-key-0123456789abcdef0123456",
            csrf_secret_env="dev-server-csrf-secret-0123456789abcdef01234",
            allow_local_repos=True,
            prune_interval_seconds=0,
            prune_until="168h",
            enable_worker=False,
            admin_password_env=args.password or None,
        )
        app = create_app(settings)
        if args.ui_dist:
            app.state.spa.dist_dir = args.ui_dist.resolve()
            app.state.spa.add_pages(build_pages(app.state.spa.dist_dir))
        seed(app)
        print(f"Act-CI dev server on http://127.0.0.1:{args.port} (data in {td})")
        # proxy_headers=False, as in cli.py: keep each connection's real address.
        uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False, log_level="info")


if __name__ == "__main__":
    main()
