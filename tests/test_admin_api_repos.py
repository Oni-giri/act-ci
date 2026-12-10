"""``/admin/api`` for the Repositories, Limits and Schedules pages (ACT-48).

Covers PR 7's list: blank credentials keep the saved ones, merging and replacing secrets, a
missing field versus ``null``, resource limits kept by edits, and errors that never repeat a
secret or a credential. Plus every route's behaviour against the server's pages.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from act_ci.admin_api_repos import repo_view
from act_ci.admin_auth import CSRF_HEADER
from act_ci.admin_api_repos_models import (
    AdminRepo,
    AdminRepoLimits,
    AdminRepos,
    AdminRepoSchedules,
)
from act_ci.app import create_app
from act_ci.branch_secrets import default_branch_only_keys
from act_ci.config import DEFAULT_TIMEOUT_SECONDS, Settings
from act_ci.schedules import ScheduleView

ORIGIN = "http://testserver"
TOKEN = "github_pat_SUPERSECRETTOKEN0123456789"
KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAAsecretkeymaterial\n-----END OPENSSH PRIVATE KEY-----"
SECRET_VALUE = "s3cr3t-value-that-must-never-come-back"
BRANCH_SECRET = "deploy-secret-value-never-shown"
SECRETS = (TOKEN, KEY, "secretkeymaterial", SECRET_VALUE, BRANCH_SECRET)


class Api:
    """A signed-in admin (this computer, no password) with a CSRF token."""

    def __init__(self, client: TestClient, app: FastAPI) -> None:
        self.client = client
        self.app = app
        resp = client.get("/admin/api/session")
        assert resp.status_code == 200
        self.token = resp.json()["csrf_token"]

    def _headers(self, csrf: bool = True) -> dict[str, str]:
        headers = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
        if csrf:
            headers[CSRF_HEADER] = self.token
        return headers

    def get(self, path: str) -> Any:
        return self.client.get("/admin/api" + path)

    def send(self, method: str, path: str, body: Any = None, *, csrf: bool = True) -> Any:
        kwargs: dict[str, Any] = {"headers": self._headers(csrf)}
        if body is not None:
            kwargs["content"] = json.dumps(body)
            kwargs["headers"]["Content-Type"] = "application/json"
        return self.client.request(method, "/admin/api" + path, **kwargs)

    @property
    def svc(self) -> Any:
        return self.app.state.service

    def row(self, name: str) -> dict[str, Any]:
        row = self.app.state.db.get_repo_by_name(name)
        assert row is not None
        return row

    def secrets(self, name: str) -> dict[str, str]:
        return self.svc.secret_box.decrypt_dict(self.row(name)["encrypted_secrets"])

    def credential(self, name: str) -> str:
        enc = self.row(name)["encrypted_credential"]
        return self.svc.secret_box.decrypt_str(enc) if enc else ""


def _no_secrets(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text
    assert "SUPERSECRET" not in text and "s3cr3t" not in text


@pytest.fixture
def api(test_settings: Settings) -> Iterator[Api]:
    app = create_app(test_settings)
    with TestClient(app) as client:
        yield Api(client, app)


def _create(api: Api, **fields: Any) -> dict[str, Any]:
    body = {"name": "app", "git_url": "https://github.com/example/app.git", **fields}
    resp = api.send("POST", "/repos", body)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---- Listing ----


def test_repos_lists_everything_the_page_shows_and_no_secret_values(api: Api) -> None:
    _create(
        api,
        credential_type="token",
        credential_value=TOKEN,
        secrets_text=f"NPM_TOKEN={SECRET_VALUE}\nexport OTHER='x'\n# comment\n",
        default_branch_secrets_text=f"DEPLOY={BRANCH_SECRET}",
        reuse_max_age_hours=12,
        max_active_runs=3,
        queue_priority=-2,
        cancel_outdated_branches=True,
        default_branch="trunk",
        job_allowed_networks=["192.168.1.20", "10.0.5.0/24"],
        runner_build="fail",
        timeout_seconds=600,
        default_image="ghcr.io/example/runner:1",
    )
    _create(api, name="zed", credential_type="none")
    assert api.send("PUT", "/git-credential", {"type": "token", "value": TOKEN}).status_code == 200
    resp = api.get("/repos")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    _no_secrets(resp.text)
    data = AdminRepos.model_validate(resp.json())
    app_repo = data.repos[0]
    assert [r.name for r in data.repos] == ["app", "zed"]
    assert [r.color for r in data.repos] == ["sky", "pink"]
    assert app_repo.credential_type == "token" and app_repo.has_credential
    assert app_repo.secret_keys == ["DEPLOY", "NPM_TOKEN", "OTHER"]
    assert app_repo.default_branch_secret_keys == ["DEPLOY"]
    assert app_repo.reuse_max_age_hours == 12
    assert (app_repo.max_active_runs, app_repo.queue_priority) == (3, -2)
    assert app_repo.cancel_outdated_branches and app_repo.default_branch == "trunk"
    assert app_repo.job_allowed_networks == ["10.0.5.0/24", "192.168.1.20/32"]
    assert app_repo.runner_build == "fail"
    assert (app_repo.timeout_seconds, app_repo.default_image) == (600, "ghcr.io/example/runner:1")
    assert not data.repos[1].has_credential and data.repos[1].secret_keys == []
    assert data.git_connection.configured and data.git_connection.type == "token"
    assert data.defaults.timeout_seconds == DEFAULT_TIMEOUT_SECONDS
    assert data.defaults.allow_dind_jobs is False
    assert data.dependency_cache is None  # off by default
    assert [s.state for s in data.slots] == ["off"] * len(data.slots) and data.slots


def test_repos_matches_the_server_page(api: Api) -> None:
    """The Jinja page builds its rows with the same function."""
    _create(api, secrets_text="A=1")
    page = api.client.get("/repos?edit=1")
    assert page.status_code == 200 and "Edit repository · app" in page.text
    row = api.row("app")
    assert repo_view(row, api.app.state.settings, 0).secret_keys == ["A"]


def test_slot_statuses_and_the_docker_switch_follow_the_server(test_settings: Settings) -> None:
    app = create_app(dataclasses.replace(test_settings, allow_dind_jobs=True, cache_max_mb=5))
    with TestClient(app) as client:
        api = Api(client, app)
        _create(api, allow_dind=True)
        data = api.get("/repos").json()
        assert data["defaults"]["allow_dind_jobs"] is True
        assert data["repos"][0]["allow_dind"] is True
        cache = data["dependency_cache"]
        assert cache["max_bytes"] == 5 * 1024 * 1024 and cache["saved_bytes"] == 0
        assert cache["problem"]  # no cache folder set up in tests
    # The same repository on a server that doesn't allow it: shown off, switch hidden.
    app2 = create_app(test_settings)
    with TestClient(app2) as client:
        api2 = Api(client, app2)  # the same data: the repository saved above
        data = api2.get("/repos").json()
        assert data["defaults"]["allow_dind_jobs"] is False
        assert data["repos"][0]["allow_dind"] is False


# ---- Adding ----


def test_add_needs_a_credential_for_per_repo_types_and_never_echoes_it(api: Api) -> None:
    resp = api.send("POST", "/repos", {"name": "app", "git_url": "https://x/y.git", "credential_type": "deploy_key"})
    assert resp.status_code == 422 and "SSH deploy key" in resp.json()["detail"]
    created = _create(api, credential_type="deploy_key", credential_value=KEY)
    assert created["has_credential"] and api.credential("app") == KEY.strip()
    _no_secrets(json.dumps(created))


def test_add_refuses_unknown_fields_and_bad_values(api: Api) -> None:
    resp = api.send("POST", "/repos", {"name": "app", "git_url": "https://x/y.git", "secrets": TOKEN})
    assert resp.status_code == 422
    _no_secrets(resp.text)
    for bad in ({"runner_build": "sometimes"}, {"credential_type": "password"},
                {"timeout_seconds": 0}, {"max_active_runs": 0}, {"queue_priority": 11},
                {"reuse_max_age_hours": 169}, {"default_branch": "-x"},
                {"job_allowed_networks": ["not a network"]}, {"git_url": "ftp://x"}):
        resp = api.send("POST", "/repos", {"name": "app", "git_url": "https://x/y.git", **bad})
        assert resp.status_code == 422, (bad, resp.text)
    assert api.app.state.db.list_repos() == []


def test_add_with_server_defaults(api: Api) -> None:
    created = _create(api)
    assert created["credential_type"] == "global"
    assert created["default_image"] == api.app.state.settings.default_runner_image
    assert created["timeout_seconds"] == DEFAULT_TIMEOUT_SECONDS
    assert created["runner_build"] == "off" and created["job_allowed_networks"] == []
    assert created["max_active_runs"] is None and created["queue_priority"] == 0


def test_add_a_name_already_taken(api: Api) -> None:
    _create(api)
    resp = api.send("POST", "/repos", {"name": "app", "git_url": "https://x/y.git"})
    assert resp.status_code == 422 and "already exists" in resp.json()["detail"]


# ---- Credentials ----


def test_blank_credential_keeps_the_saved_one(api: Api) -> None:
    repo = _create(api, credential_type="token", credential_value=TOKEN)
    for body in ({"credential_value": ""}, {"credential_value": "   "}, {"credential_value": None}, {}):
        resp = api.send("PUT", f"/repos/{repo['id']}", {"credential_type": "token", **body})
        assert resp.status_code == 200, resp.text
        assert api.credential("app") == TOKEN
    resp = api.send("PUT", f"/repos/{repo['id']}", {"credential_value": "github_pat_NEW"})
    assert resp.status_code == 200 and api.credential("app") == "github_pat_NEW"


def test_switching_credential_type_needs_the_new_value(api: Api) -> None:
    """A saved token never becomes a "deploy key" (the server's page would relabel it)."""
    repo = _create(api, credential_type="token", credential_value=TOKEN)
    resp = api.send("PUT", f"/repos/{repo['id']}", {"credential_type": "deploy_key", "credential_value": ""})
    assert resp.status_code == 422 and "Paste the SSH deploy key" in resp.json()["detail"]
    assert api.row("app")["credential_type"] == "token" and api.credential("app") == TOKEN
    resp = api.send("PUT", f"/repos/{repo['id']}", {"credential_type": "deploy_key", "credential_value": KEY})
    assert resp.status_code == 200 and api.credential("app") == KEY.strip()
    # Global or public drops the per-repo credential; going back needs a new one.
    assert api.send("PUT", f"/repos/{repo['id']}", {"credential_type": "global"}).json()["has_credential"] is False
    assert api.credential("app") == ""
    resp = api.send("PUT", f"/repos/{repo['id']}", {"credential_type": "token"})
    assert resp.status_code == 422


def test_a_credential_for_a_type_that_has_none_is_refused_not_dropped(api: Api) -> None:
    repo = _create(api)  # the account connection ("global")
    for body in ({"credential_value": TOKEN}, {"credential_type": "none", "credential_value": TOKEN},
                 {"credential_type": "global", "credential_value": TOKEN}):
        resp = api.send("PUT", f"/repos/{repo['id']}", body)
        assert resp.status_code == 422, body
        assert "token or deploy_key" in resp.json()["detail"] and TOKEN not in resp.text
    row = api.row("app")
    assert row["credential_type"] == "global" and api.credential("app") == ""
    for kind in ("none", "global"):
        resp = api.send("POST", "/repos", {"name": f"n{kind}", "git_url": "https://x/y.git",
                                           "credential_type": kind, "credential_value": KEY})
        assert resp.status_code == 422 and "PRIVATE KEY" not in resp.text
    # Blank still goes through, as do blanks of spaces.
    resp = api.send("PUT", f"/repos/{repo['id']}", {"credential_type": "none", "credential_value": "  "})
    assert resp.status_code == 200 and resp.json()["credential_type"] == "none"


def test_git_connection_connect_keep_replace_disconnect(api: Api) -> None:
    # Blank the first time: refused, nothing echoed.
    resp = api.send("PUT", "/git-credential", {"type": "token", "value": ""})
    assert resp.status_code == 422
    resp = api.send("PUT", "/git-credential", {"type": "token", "value": TOKEN})
    assert resp.status_code == 200 and resp.json()["configured"] and resp.json()["type"] == "token"
    _no_secrets(resp.text)
    stored = api.app.state.db.get_global_git_credential()["encrypted_git_credential"]
    # Blank keeps it.
    resp = api.send("PUT", "/git-credential", {"type": "token"})
    assert resp.status_code == 200
    assert api.app.state.db.get_global_git_credential()["encrypted_git_credential"] == stored
    # Blank with another type: refused (the server's page would silently keep the token).
    resp = api.send("PUT", "/git-credential", {"type": "deploy_key", "value": ""})
    assert resp.status_code == 422 and "the saved connection is a HTTPS access token" in resp.json()["detail"]
    # Replace.
    resp = api.send("PUT", "/git-credential", {"type": "deploy_key", "value": KEY})
    assert resp.status_code == 200 and resp.json()["type"] == "deploy_key"
    enc = api.app.state.db.get_global_git_credential()["encrypted_git_credential"]
    assert api.svc.secret_box.decrypt_str(enc) == KEY.strip()
    # Disconnect, even with a value sent.
    resp = api.send("PUT", "/git-credential", {"type": "none", "value": TOKEN})
    assert resp.status_code == 200 and resp.json() == {**resp.json(), "configured": False, "type": "none"}
    assert api.app.state.db.get_global_git_credential()["encrypted_git_credential"] == ""
    assert api.get("/repos").json()["git_connection"]["configured"] is False


# ---- Secrets ----


def test_secrets_merge_by_default_and_replace_on_request(api: Api) -> None:
    repo = _create(api, secrets_text=f"A=1\nB={SECRET_VALUE}")
    resp = api.send("PUT", f"/repos/{repo['id']}", {"secrets_text": "B=2\nC=3"})
    assert resp.status_code == 200 and resp.json()["secret_keys"] == ["A", "B", "C"]
    assert api.secrets("app") == {"A": "1", "B": "2", "C": "3"}
    resp = api.send("PUT", f"/repos/{repo['id']}", {"secrets_text": "D=4", "replace_secrets": True})
    assert resp.json()["secret_keys"] == ["D"] and api.secrets("app") == {"D": "4"}
    # Replace with nothing typed removes them all (the server's page does the same).
    resp = api.send("PUT", f"/repos/{repo['id']}", {"replace_secrets": True})
    assert resp.json()["secret_keys"] == [] and api.secrets("app") == {}
    # Without secrets_text, nothing changes.
    api.send("PUT", f"/repos/{repo['id']}", {"secrets_text": "E=5"})
    api.send("PUT", f"/repos/{repo['id']}", {"name": "app"})
    assert api.secrets("app") == {"E": "5"}


def test_default_branch_only_secrets_and_their_marks(api: Api) -> None:
    repo = _create(api, secrets_text="A=1\nB=2", default_branch_secrets_text=f"D={BRANCH_SECRET}")
    assert repo["default_branch_secret_keys"] == ["D"]
    rid = repo["id"]
    # Missing marks: kept, and new default-branch secrets are added to them.
    resp = api.send("PUT", f"/repos/{rid}", {"default_branch_secrets_text": "E=5"})
    assert resp.json()["default_branch_secret_keys"] == ["D", "E"]
    # Given marks: exactly those (plus any new default-branch secrets).
    resp = api.send("PUT", f"/repos/{rid}", {"default_branch_secret_keys": ["A"], "default_branch_secrets_text": "F=6"})
    assert resp.json()["default_branch_secret_keys"] == ["A", "F"]
    # null: none.
    resp = api.send("PUT", f"/repos/{rid}", {"default_branch_secret_keys": None})
    assert resp.json()["default_branch_secret_keys"] == []
    # A mark for a secret that doesn't exist is dropped.
    resp = api.send("PUT", f"/repos/{rid}", {"default_branch_secret_keys": ["A", "NOPE"]})
    assert resp.json()["default_branch_secret_keys"] == ["A"]
    assert default_branch_only_keys(api.row("app")) == {"A"}


@pytest.mark.parametrize(
    "text, message",
    [
        (TOKEN, "Workflow secrets, line 1: expected KEY=VALUE"),
        (f"A=1\n{SECRET_VALUE}", "Workflow secrets, line 2: expected KEY=VALUE"),
        # A value pasted alone, with "=" in it: its first part would be shown as a "name".
        (f"{TOKEN}-x==", "Workflow secrets, line 1: a name has letters"),
        (f"=={SECRET_VALUE}", "Workflow secrets, line 1: the name before = is missing"),
        (f"MY KEY={SECRET_VALUE}", "Workflow secrets, line 1: a name has letters"),
    ],
)
def test_secret_errors_name_the_line_never_the_text(api: Api, text: str, message: str) -> None:
    repo = _create(api, secrets_text="KEEP=1")
    for method, path, body in (
        ("PUT", f"/repos/{repo['id']}", {"secrets_text": text, "credential_value": TOKEN, "credential_type": "token"}),
        ("POST", "/repos", {"name": "new", "git_url": "https://x/y.git", "secrets_text": text}),
    ):
        resp = api.send(method, path, body)
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"].startswith(message)
        _no_secrets(resp.text)
    assert api.secrets("app") == {"KEEP": "1"} and api.credential("app") == ""


def test_validation_errors_never_repeat_credentials(api: Api) -> None:
    repo = _create(api)
    for body in (
        {"credential_value": 12345, "name": TOKEN},
        {"credential_value": TOKEN, "timeout_seconds": TOKEN},
        {"secrets_text": ["A=" + SECRET_VALUE]},
        {"credential_value": TOKEN, "unknown": KEY},
        {"credential_value": TOKEN, "name": None},
        {"credential_value": TOKEN * 3000},
    ):
        resp = api.send("PUT", f"/repos/{repo['id']}", body)
        assert resp.status_code == 422, body
        _no_secrets(resp.text)
    resp = api.send("PUT", "/git-credential", {"type": "password", "value": TOKEN})
    assert resp.status_code == 422
    _no_secrets(resp.text)


# ---- Missing versus null ----


def _full(api: Api) -> dict[str, Any]:
    return _create(
        api,
        default_image="img:1",
        reuse_max_age_hours=5,
        max_active_runs=4,
        queue_priority=3,
        cancel_outdated_branches=True,
        default_branch="trunk",
        job_allowed_networks=["10.0.0.0/8"],
        runner_build="fallback",
        secrets_text="A=1",
        default_branch_secrets_text="D=2",
        timeout_seconds=900,
    )


def test_a_missing_field_keeps_the_saved_value(api: Api) -> None:
    repo = _full(api)
    resp = api.send("PUT", f"/repos/{repo['id']}", {})
    assert resp.status_code == 200
    after = resp.json()
    assert {k: v for k, v in after.items() if k != "updated_at"} == {
        k: v for k, v in repo.items() if k != "updated_at"
    }
    # Each field on its own: only that field changes.
    for field, value in (
        ("name", "renamed"), ("git_url", "https://github.com/example/b.git"),
        ("timeout_seconds", 60), ("cancel_outdated_branches", False), ("runner_build", "off"),
        ("default_image", "img:2"), ("reuse_max_age_hours", 1), ("max_active_runs", 9),
        ("queue_priority", -1), ("default_branch", "dev"), ("job_allowed_networks", ["10.1.0.0/16"]),
    ):
        before = api.get("/repos").json()["repos"][0]
        resp = api.send("PUT", f"/repos/{repo['id']}", {field: value})
        assert resp.status_code == 200, (field, resp.text)
        now = resp.json()
        changed = {k for k in now if now[k] != before[k]} - {"updated_at"}
        assert changed == {field}, (field, changed)


@pytest.mark.parametrize(
    "field, cleared",
    [
        ("default_image", None),  # null: the server's default image
        ("reuse_max_age_hours", 0),
        ("max_active_runs", None),
        ("queue_priority", 0),
        ("default_branch", ""),
        ("job_allowed_networks", []),
        ("default_branch_secret_keys", []),
    ],
)
def test_null_clears_a_field(api: Api, field: str, cleared: Any) -> None:
    repo = _full(api)
    resp = api.send("PUT", f"/repos/{repo['id']}", {field: None})
    assert resp.status_code == 200, resp.text
    expected = api.app.state.settings.default_runner_image if field == "default_image" else cleared
    assert resp.json()[field] == expected
    assert api.secrets("app") == {"A": "1", "D": "2"}


@pytest.mark.parametrize(
    "field",
    ["name", "git_url", "credential_type", "timeout_seconds", "allow_dind",
     "cancel_outdated_branches", "runner_build", "replace_secrets"],
)
def test_null_is_refused_where_a_field_cant_be_cleared(api: Api, field: str) -> None:
    repo = _full(api)
    resp = api.send("PUT", f"/repos/{repo['id']}", {field: None})
    assert resp.status_code == 422 and resp.json()["fields"][0]["loc"][-1] == field


def test_edits_keep_resource_limits(api: Api) -> None:
    repo = _create(api)
    api.app.state.db.set_repo_resource_limits(repo["id"], default_ram_mb=2048, default_cpus=1.5)
    resp = api.send("PUT", f"/repos/{repo['id']}", {"name": "app2", "secrets_text": "A=1"})
    assert resp.status_code == 200
    assert (resp.json()["default_ram_mb"], resp.json()["default_cpus"]) == (2048, 1.5)
    row = api.row("app2")
    assert (row["default_ram_mb"], row["default_cpus"]) == (2048, 1.5)
    # Not settable here at all.
    resp = api.send("PUT", f"/repos/{repo['id']}", {"default_ram_mb": None})
    assert resp.status_code == 422 and api.row("app2")["default_ram_mb"] == 2048


def test_a_failed_edit_changes_nothing(api: Api) -> None:
    repo = _full(api)
    before = api.row("app")
    for body in (
        {"max_active_runs": 5000, "name": "other"},
        {"job_allowed_networks": ["nope"], "secrets_text": "Z=1"},
        {"default_branch": "bad..name", "queue_priority": 1},
        {"secrets_text": "bad line", "max_active_runs": 1},
        {"runner_build": "x", "name": "other"},
    ):
        assert api.send("PUT", f"/repos/{repo['id']}", body).status_code == 422, body
    assert api.row("app") == before


def test_edit_and_remove_an_unknown_repo(api: Api) -> None:
    assert api.send("PUT", "/repos/99", {"name": "x"}).json()["code"] == "not_found"
    assert api.send("DELETE", "/repos/99").status_code == 404
    assert api.send("POST", "/repos/99/run").status_code == 404


# ---- Remove, Run HEAD, CSRF ----


def test_remove_run_head_and_csrf(api: Api) -> None:
    repo = _create(api)
    # Changes need the CSRF token.
    for method, path in (("POST", "/repos"), ("PUT", f"/repos/{repo['id']}"), ("DELETE", f"/repos/{repo['id']}"),
                         ("POST", f"/repos/{repo['id']}/run"), ("PUT", "/git-credential"),
                         ("POST", "/dependency-cache/clear"), ("PUT", f"/repos/{repo['id']}/limits"),
                         ("POST", f"/repos/{repo['id']}/limits/accept"),
                         ("POST", f"/repos/{repo['id']}/schedules"), ("PUT", f"/repos/{repo['id']}/schedules/1"),
                         ("DELETE", f"/repos/{repo['id']}/schedules/1")):
        resp = api.send(method, path, {}, csrf=False)
        assert resp.status_code == 403 and resp.json()["code"] == "csrf_invalid", (method, path)
    resp = api.send("POST", f"/repos/{repo['id']}/run")
    assert resp.status_code == 200
    run = api.app.state.db.get_run(resp.json()["run_id"])
    assert run["requested_ref"] == "HEAD" and run["status"] == "queued" and run["repo_name"] == "app"
    resp = api.send("DELETE", f"/repos/{repo['id']}")
    assert resp.status_code == 200 and resp.json() == {"id": repo["id"], "name": "app"}
    assert api.app.state.db.list_repos() == []
    assert api.app.state.db.get_run(run["id"]) is None


def test_ids_too_big_for_sqlite_are_not_found(api: Api) -> None:
    """An id past SQLite's integer range is "not found", never a 500 from the driver."""
    repo = _create(api)
    huge = "99999999999999999999"
    for method, path in (("GET", f"/repos/{huge}/limits"), ("GET", f"/repos/{huge}/schedules"),
                         ("PUT", f"/repos/{huge}"), ("DELETE", f"/repos/{huge}"), ("POST", f"/repos/{huge}/run"),
                         ("PUT", f"/repos/{huge}/limits"), ("POST", f"/repos/{huge}/limits/accept"),
                         ("POST", f"/repos/{huge}/schedules"),
                         ("PUT", f"/repos/{repo['id']}/schedules/{huge}"), ("DELETE", f"/repos/{repo['id']}/schedules/{huge}")):
        body = {"cron": "@daily", "ref": "main"} if "schedules" in path and method != "DELETE" else {}
        if path.endswith("/limits"):
            body = {"ram_mb": None, "cpus": None}
        if path.endswith("/accept"):
            body = {"workflow": "", "ram_mb": 512}
        resp = api.send(method, path, body) if method != "GET" else api.get(path)
        assert resp.status_code == 404, (method, path, resp.text)


def test_dependency_cache_clear(test_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app(test_settings)) as client:
        api = Api(client, client.app)  # type: ignore[arg-type]
        resp = api.send("POST", "/dependency-cache/clear")
        assert resp.status_code == 409 and resp.json()["code"] == "conflict"
    app = create_app(dataclasses.replace(test_settings, cache_max_mb=10))
    with TestClient(app) as client:
        api = Api(client, app)
        cache = app.state.worker.dep_cache
        monkeypatch.setattr(cache, "clear", lambda: 4096)
        resp = api.send("POST", "/dependency-cache/clear")
        assert resp.status_code == 200 and resp.json() == {"cleared_bytes": 4096}

        def broken() -> int:
            raise sqlite3.DatabaseError("damaged /secret/path")

        monkeypatch.setattr(cache, "clear", broken)
        resp = api.send("POST", "/dependency-cache/clear")
        assert resp.status_code == 500 and resp.json()["detail"] == "The dependency cache could not be cleared"


# ---- Limits ----


@pytest.fixture
def limits_api(tmp_path: Path) -> Iterator[tuple[Api, dict[str, Any]]]:
    from tests.test_insights import _app

    app, repo, _ = _app(tmp_path)
    with TestClient(app) as client:
        yield Api(client, app), repo


def test_limits_show_the_server_budget_and_suggestions(limits_api: tuple[Api, dict[str, Any]]) -> None:
    from tests.test_insights import WF, _run

    api, repo = limits_api
    for _ in range(10):
        _run(api.app, peak_mb=1000)
    _run(api.app, peak_mb=None, oom=True, requested_ram_mb=1500, status="failed")
    resp = api.get(f"/repos/{repo['id']}/limits")
    assert resp.status_code == 200
    data = AdminRepoLimits.model_validate(resp.json())
    assert data.limits.server.enforced and data.limits.server.ram_budget_mb == 8192
    assert data.limits.order == ["request", "workflow", "repo", "default"]
    assert data.suggestion_min_runs == 10 and data.suggestion_headroom_pct == 30
    (sg,) = data.suggestions
    assert sg.workflow == WF and sg.ready and sg.suggested_ram_mb == 1300
    assert sg.current_ram_mb == 4096 and sg.current_source == "default"
    assert sg.oom_runs == 1 and sg.oom_warning and sg.oom_max_limit_mb == 1500
    assert api.get("/repos/999/limits").status_code == 404


def test_limits_set_clear_and_accept(limits_api: tuple[Api, dict[str, Any]]) -> None:
    api, repo = limits_api
    rid = repo["id"]
    resp = api.send("PUT", f"/repos/{rid}/limits", {"ram_mb": 2048, "cpus": 1.5})
    assert resp.status_code == 200
    assert (resp.json()["limits"]["default_ram_mb"], resp.json()["limits"]["default_cpus"]) == (2048, 1.5)
    resp = api.send("PUT", f"/repos/{rid}/limits", {"workflow": " .github/workflows/ci.yml ", "cpus": 2})
    wfs = resp.json()["limits"]["workflows"]
    assert [(w["workflow"], w["ram_mb"], w["cpus"]) for w in wfs] == [(".github/workflows/ci.yml", None, 2.0)]
    # Accept keeps the CPU limit, for a workflow and for the repository.
    resp = api.send("POST", f"/repos/{rid}/limits/accept", {"workflow": ".github/workflows/ci.yml", "ram_mb": 1300})
    assert resp.status_code == 200
    w = resp.json()["limits"]["workflows"][0]
    assert (w["ram_mb"], w["cpus"]) == (1300, 2.0)
    resp = api.send("POST", f"/repos/{rid}/limits/accept", {"workflow": None, "ram_mb": 1000})
    assert (resp.json()["limits"]["default_ram_mb"], resp.json()["limits"]["default_cpus"]) == (1000, 1.5)
    # Clear a workflow, and the repository defaults.
    resp = api.send("PUT", f"/repos/{rid}/limits", {"workflow": ".github/workflows/ci.yml"})
    assert resp.json()["limits"]["workflows"] == []
    resp = api.send("PUT", f"/repos/{rid}/limits", {"ram_mb": None, "cpus": None})
    assert (resp.json()["limits"]["default_ram_mb"], resp.json()["limits"]["default_cpus"]) == (None, None)
    # Over the budget, too small, a bad path: refused with the server's messages.
    resp = api.send("PUT", f"/repos/{rid}/limits", {"ram_mb": 9000})
    assert resp.status_code == 422 and "ACT_CI_RAM_BUDGET_MB" in resp.json()["detail"]
    assert api.send("PUT", f"/repos/{rid}/limits", {"ram_mb": 10}).status_code == 422
    assert api.send("PUT", f"/repos/{rid}/limits", {"workflow": "../x.yml", "ram_mb": 100}).status_code == 422
    assert api.send("PUT", f"/repos/{rid}/limits", {"cpus": "inf"}).status_code == 422
    assert api.send("POST", f"/repos/{rid}/limits/accept", {"workflow": "../x", "ram_mb": 100}).status_code == 422


# ---- Schedules ----


def test_schedules_list_add_edit_remove(api: Api) -> None:
    repo = _create(api, default_branch="trunk")
    rid = repo["id"]
    data = AdminRepoSchedules.model_validate(api.get(f"/repos/{rid}/schedules").json())
    assert (data.repo_name, data.default_ref, data.schedules) == ("app", "trunk", [])
    assert data.min_interval_minutes == 10 and data.max_schedules == 20 and not data.draining
    resp = api.send("POST", f"/repos/{rid}/schedules", {"cron": "0 3 * * *", "ref": "trunk", "workflow": " ", "event": ""})
    assert resp.status_code == 200, resp.text
    sched = ScheduleView.model_validate(resp.json())
    assert sched.enabled and sched.next_run_at and sched.next_run_at.endswith("Z")
    assert sched.next_run_at[11:16] == "03:00" and sched.workflow is None and sched.event is None
    resp = api.send("PUT", f"/repos/{rid}/schedules/{sched.id}",
                    {"cron": "@daily", "ref": "main", "workflow": ".github/workflows/ci.yml", "event": "push", "enabled": False})
    edited = ScheduleView.model_validate(resp.json())
    assert (edited.cron, edited.ref, edited.workflow, edited.event, edited.enabled, edited.next_run_at) == (
        "@daily", "main", ".github/workflows/ci.yml", "push", False, None)
    for bad in ({"cron": "* * * * *", "ref": "main"}, {"cron": "nope", "ref": "main"},
                {"cron": "0 3 * * *", "ref": ""}, {"cron": "0 3 * * *", "ref": "main", "event": "bad event"},
                {"cron": "0 3 * * *", "ref": "main", "workflow": "../x.yml"}):
        resp = api.send("POST", f"/repos/{rid}/schedules", bad)
        assert resp.status_code == 422, bad
    other = _create(api, name="other")
    # Another repository's schedule can't be changed or removed through this one.
    assert api.send("PUT", f"/repos/{other['id']}/schedules/{sched.id}", {"cron": "@daily", "ref": "x"}).status_code == 404
    assert api.send("DELETE", f"/repos/{other['id']}/schedules/{sched.id}").status_code == 404
    resp = api.send("DELETE", f"/repos/{rid}/schedules/{sched.id}")
    assert resp.status_code == 200 and resp.json()["id"] == sched.id
    assert api.send("DELETE", f"/repos/{rid}/schedules/{sched.id}").status_code == 404
    assert api.get(f"/repos/{rid}/schedules").json()["schedules"] == []
    assert api.get("/repos/999/schedules").status_code == 404


def test_schedules_cap(api: Api) -> None:
    repo = _create(api)
    for i in range(20):
        assert api.send("POST", f"/repos/{repo['id']}/schedules", {"cron": f"{i} 3 * * *", "ref": "main"}).status_code == 200
    resp = api.send("POST", f"/repos/{repo['id']}/schedules", {"cron": "0 4 * * *", "ref": "main"})
    assert resp.status_code == 422 and "at most 20" in resp.json()["detail"]


# ---- Speed: no N+1 ----


def test_repos_reads_a_fixed_number_of_queries(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(30):
        _create(api, name=f"r{i:02d}", secrets_text="A=1")
    db = api.app.state.db
    queries: list[str] = []
    real = db._connect

    def counting() -> Any:
        conn = real()
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(db, "_connect", counting)
    assert api.get("/repos").status_code == 200
    selects = [q for q in queries if q.lstrip().upper().startswith("SELECT")]
    assert len(selects) <= 3, selects  # repos and the Git connection, whatever the count


def test_admin_repo_model_has_no_secret_fields() -> None:
    fields = set(AdminRepo.model_fields)
    assert not fields & {"credential_value", "encrypted_credential", "encrypted_secrets", "secrets"}
