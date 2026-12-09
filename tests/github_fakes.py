"""A fake GitHub API for Level 1 tests. Nothing here ever talks to the real GitHub."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx

from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.github import GitHubClient

FAKE_API = "https://api.github.test"


def sha(n: int | str) -> str:
    return hashlib.sha1(str(n).encode()).hexdigest()


def pull(
    number: int,
    head_sha: str,
    *,
    repo: str = "example/app",
    head_repo: str | None = None,
    repo_id: int = 1000,
    head_repo_id: int | None = None,
    head_ref: str = "feature",
    base_ref: str = "main",
) -> dict[str, Any]:
    """A pull request object shaped like GitHub's."""
    head_full = repo if head_repo is None else head_repo
    if head_repo_id is None:
        head_repo_id = repo_id if head_full == repo else repo_id + 1
    head_repo_obj = (
        None if head_full == "" else {"full_name": head_full, "id": head_repo_id}
    )
    return {
        "number": number,
        "state": "open",
        "head": {"ref": head_ref, "sha": head_sha, "repo": head_repo_obj},
        "base": {"ref": base_ref, "sha": sha("base"), "repo": {"full_name": repo, "id": repo_id}},
    }


class FakeGitHub:
    """Records every request and answers like GitHub's REST API."""

    def __init__(self) -> None:
        self.pulls: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[httpx.Request] = []
        self.statuses: list[dict[str, Any]] = []
        self.fail_repos: set[str] = set()
        self.rate_limited = False
        self.unreachable = False
        self.status_fail = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.unreachable:
            raise httpx.ConnectError("unreachable", request=request)
        if self.rate_limited:
            return httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9999999999"},
                json={"message": "API rate limit exceeded"},
            )
        parts = request.url.path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "repos" and parts[3] == "pulls":
            full = f"{parts[1]}/{parts[2]}"
            if full in self.fail_repos:
                return httpx.Response(500, json={"message": "Server Error"})
            items = self.pulls.get(full, [])
            page = int(request.url.params.get("page", "1"))
            per_page = int(request.url.params.get("per_page", "30"))
            return httpx.Response(200, json=items[(page - 1) * per_page : page * per_page])
        if len(parts) == 5 and parts[0] == "repos" and parts[3] == "statuses":
            if self.status_fail:
                return httpx.Response(502, json={"message": "Bad Gateway"})
            body = json.loads(request.content)
            self.statuses.append(
                {
                    "repo": f"{parts[1]}/{parts[2]}",
                    "sha": parts[4],
                    "auth": request.headers.get("authorization"),
                    **body,
                }
            )
            return httpx.Response(201, json={"id": len(self.statuses)})
        return httpx.Response(404, json={"message": "Not Found"})

    def client(self) -> GitHubClient:
        return GitHubClient(transport=httpx.MockTransport(self.handler), base_url=FAKE_API)

    def pull_list_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/pulls")]


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        docker_binary="nonexistent-docker-cli",
        master_key_env="github-test-master-key-minimum-32-bytes!!",
        csrf_secret_env="github-test-csrf-secret-minimum-32-bytes!",
    )
    return dataclasses.replace(base, **overrides)


def make_app(tmp_path: Path, fake: FakeGitHub, **overrides: Any):
    app = create_app(make_settings(tmp_path, **overrides))
    app.state.github.client = fake.client()
    return app


def add_github_repo(app, name: str = "app", git_url: str = "https://github.com/example/app.git",
                    *, auto_run: bool = True, statuses: bool = False) -> dict[str, Any]:
    repo = app.state.service.create_repo_admin(name=name, git_url=git_url, credential_type="none")
    app.state.github.set_repo_options_admin(
        repo["id"], pr_auto_run=auto_run, post_statuses=statuses
    )
    return repo


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def pr_runs(app, repo_name: str = "app") -> list[dict[str, Any]]:
    return [
        r
        for r in app.state.db.list_runs(repo_name=repo_name, limit=500)
        if (r.get("run_group") or "").startswith("pr-")
    ]
