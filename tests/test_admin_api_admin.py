"""``/admin/api`` for the admin pages (ACT-49): API tokens, Activity, Backup, GitHub and Impact.

Covers access, CSRF, other sites and bearer tokens on every route; the one-time token value;
GitHub tokens and the webhook secret never returned; fork-commit approval recording who approved;
and that errors never repeat what was submitted.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from act_ci import github_store as store
from act_ci.admin_api_admin import admin_pages_router
from act_ci.app import create_app
from act_ci.config import Settings
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pr_runs, pull, sha

ORIGIN = "http://testserver"
PASSWORD = "correct-horse-battery"
GH_READ = "github_pat_READ_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
GH_STATUS = "github_pat_STATUS_bbbbbbbbbbbbbbbbbbbbbbbbbbbb"
WEBHOOK = "whsec-0123456789abcdef-SECRET"


def _session(client: TestClient) -> str:
    resp = client.get("/admin/api/session")
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def _send(client: TestClient, method: str, url: str, body: Any = None, **headers: str) -> Any:
    sent = {"Origin": ORIGIN, "X-CSRF-Token": _session(client), **headers}
    return client.request(method, url, json=body, headers=sent)


def _error(resp: Any) -> tuple[int, str]:
    return resp.status_code, resp.json().get("code")


@pytest.fixture
def api(app_instance: FastAPI):
    with TestClient(app_instance) as c:
        yield c


def _routes() -> list[tuple[str, str]]:
    out = []
    for route in admin_pages_router.routes:
        assert isinstance(route, APIRoute)
        url = route.path.replace("{token_id}", "1").replace("{repo_id}", "1")
        url = url.replace("{commit_id}", "1")
        out += [(m, url) for m in route.methods]
    return out


def test_the_routes_are_the_planned_ones() -> None:
    assert sorted(_routes()) == sorted([
        ("GET", "/admin/api/tokens"),
        ("POST", "/admin/api/tokens"),
        ("POST", "/admin/api/tokens/1/revoke"),
        ("PUT", "/admin/api/tokens/1/queue"),
        ("GET", "/admin/api/activity"),
        ("GET", "/admin/api/backup"),
        ("GET", "/admin/api/github"),
        ("PUT", "/admin/api/github/settings"),
        ("PUT", "/admin/api/github/webhook-settings"),
        ("PUT", "/admin/api/github/repos/1"),
        ("POST", "/admin/api/github/commits/1/approve"),
        ("GET", "/admin/api/impact"),
        ("PUT", "/admin/api/impact/settings"),
    ])


# ---- Access, CSRF, other sites, bearer tokens ----


def test_signed_out_gets_401_on_every_route(test_settings: Settings) -> None:
    app = create_app(dataclasses.replace(test_settings, admin_password_env=PASSWORD))
    client = TestClient(app, follow_redirects=False)
    for method, url in _routes():
        resp = client.request(method, url, json={}, headers={"Origin": ORIGIN})
        assert _error(resp) == (401, "login_required"), (method, url)
        assert resp.headers["cache-control"] == "no-store"


def test_other_computers_are_refused_on_every_route(app_instance: FastAPI) -> None:
    client = TestClient(app_instance, client=("10.1.2.3", 5000))
    for method, url in _routes():
        resp = client.request(method, url, json={}, headers={"Origin": ORIGIN})
        assert _error(resp) == (403, "access_refused"), (method, url)


def test_bearer_tokens_are_refused_on_every_route(api: TestClient, app_instance: FastAPI) -> None:
    _, token = app_instance.state.service.create_token(name="op", role="operator")
    for method, url in _routes():
        resp = _send(api, method, url, {}, Authorization=f"Bearer {token}")
        assert _error(resp) == (403, "bearer_rejected"), (method, url)


def test_changes_need_the_csrf_token_and_this_site(api: TestClient) -> None:
    for method, url in _routes():
        if method == "GET":
            continue
        no_token = api.request(method, url, json={}, headers={"Origin": ORIGIN})
        assert _error(no_token) == (403, "csrf_invalid"), (method, url)
        cross = _send(api, method, url, {}, Origin="https://evil.example")
        assert _error(cross) == (403, "origin_rejected"), (method, url)


# ---- API tokens ----


def _all_gets(api: TestClient) -> str:
    """Every GET response of /admin/api, as one text."""
    urls = ["/admin/api/session", "/admin/api/shell", "/admin/api/tokens", "/admin/api/activity",
            "/admin/api/backup", "/admin/api/github", "/admin/api/impact"]
    texts = []
    for url in urls:
        resp = api.get(url)
        assert resp.status_code == 200, (url, resp.text)
        texts.append(resp.text)
    return "\n".join(texts)


def test_a_new_token_is_shown_once_and_never_again(api: TestClient, app_instance: FastAPI) -> None:
    created = _send(api, "POST", "/admin/api/tokens",
                    {"name": "ci-bot", "role": "operator", "max_active_runs": 3, "queue_priority": -2})
    assert created.status_code == 201, created.text
    body = created.json()
    value = body["value"]
    assert value.startswith("actci_") and len(value) > 30
    assert created.headers["cache-control"] == "no-store"
    token = body["token"]
    assert token["name"] == "ci-bot" and token["role"] == "operator"
    assert token["max_active_runs"] == 3 and token["queue_priority"] == -2
    assert value.startswith(token["token_prefix"])
    assert token["revoked_at"] is None and token["last_used_at"] is None
    assert set(token) == {"id", "name", "role", "token_prefix", "created_at", "last_used_at",
                          "revoked_at", "max_active_runs", "queue_priority"}

    # It works, and it's in no later response, not even its hash.
    principal = app_instance.state.service.authenticate_bearer(f"Bearer {value}", source="api", attempted_action="runs.list")
    assert principal.token_name == "ci-bot"
    with app_instance.state.db.connection() as conn:
        token_hash = conn.execute("SELECT token_hash FROM tokens").fetchone()[0]
    later = _all_gets(api)
    assert value not in later and token_hash not in later
    assert value[len(token["token_prefix"]):] not in later

    listed = api.get("/admin/api/tokens").json()
    assert [t["name"] for t in listed["tokens"]] == ["ci-bot"]
    assert listed["limits"] == {"max_active_runs_max": 1000, "priority_min": -10, "priority_max": 10}


def test_viewer_tokens_and_no_limit(api: TestClient) -> None:
    created = _send(api, "POST", "/admin/api/tokens",
                    {"name": "reader", "role": "viewer", "max_active_runs": None})
    assert created.status_code == 201
    assert created.json()["token"]["role"] == "viewer"
    assert created.json()["token"]["max_active_runs"] is None
    assert created.json()["token"]["queue_priority"] == 0


@pytest.mark.parametrize("body,message", [
    ({"name": "x", "role": "operator", "max_active_runs": 0},
     "Max active runs must be between 1 and 1000, or blank for no limit"),
    ({"name": "x", "role": "operator", "queue_priority": 11}, "Priority must be between -10 and 10"),
    ({"name": "   ", "role": "operator"}, "Token name must be 1–128 characters"),
    ({"name": "n" * 129, "role": "operator"}, "Token name must be 1–128 characters"),
])
def test_bad_tokens_create_nothing(api: TestClient, app_instance: FastAPI, body: dict,
                                   message: str) -> None:
    resp = _send(api, "POST", "/admin/api/tokens", body)
    assert resp.status_code == 422
    assert resp.json()["detail"] == message
    assert app_instance.state.service.list_tokens() == []


def test_token_validation_errors_dont_repeat_what_was_sent(api: TestClient,
                                                           app_instance: FastAPI) -> None:
    for body in ({"name": "sekrit-name", "role": "sekrit-role"},
                 {"name": "sekrit-name", "role": "viewer", "max_active_runs": "sekrit"},
                 {"name": "sekrit-name", "role": "viewer", "sekrit_field": 1}):
        resp = _send(api, "POST", "/admin/api/tokens", body)
        assert _error(resp) == (422, "invalid_request")
        assert "sekrit" not in resp.text
    assert app_instance.state.service.list_tokens() == []


def test_queue_limits_and_revoke(api: TestClient) -> None:
    tid = _send(api, "POST", "/admin/api/tokens", {"name": "a", "role": "operator"}).json()["token"]["id"]
    saved = _send(api, "PUT", f"/admin/api/tokens/{tid}/queue",
                  {"max_active_runs": 5, "queue_priority": 4})
    assert saved.status_code == 200
    assert (saved.json()["max_active_runs"], saved.json()["queue_priority"]) == (5, 4)
    cleared = _send(api, "PUT", f"/admin/api/tokens/{tid}/queue",
                    {"max_active_runs": None, "queue_priority": 0})
    assert (cleared.json()["max_active_runs"], cleared.json()["queue_priority"]) == (None, 0)
    bad = _send(api, "PUT", f"/admin/api/tokens/{tid}/queue", {"max_active_runs": 1001})
    assert bad.status_code == 422
    missing = _send(api, "PUT", "/admin/api/tokens/999/queue", {})
    assert missing.json() == {"detail": "Token not found", "code": "not_found"}
    for field, typed, message in (("max_active_runs", "1.5", "Max active runs must be a whole number"),
                                  ("queue_priority", "high", "Priority must be a whole number"),
                                  ("max_active_runs", "", None)):
        resp = _send(api, "PUT", f"/admin/api/tokens/{tid}/queue", {field: typed})
        if message is None:
            assert resp.status_code == 200 and resp.json()["max_active_runs"] is None
        else:
            assert resp.json() == {"detail": message, "code": "invalid_request"}, resp.text

    revoked = _send(api, "POST", f"/admin/api/tokens/{tid}/revoke")
    assert revoked.status_code == 200 and revoked.json()["revoked_at"]
    again = _send(api, "POST", f"/admin/api/tokens/{tid}/revoke")
    assert again.json()["revoked_at"] == revoked.json()["revoked_at"]
    assert _error(_send(api, "POST", "/admin/api/tokens/999/revoke")) == (404, "not_found")
    assert api.get("/admin/api/shell").json()["counts"]["active_tokens"] == 0


# ---- Activity ----


def _audit(app: FastAPI, n: int, result: str = "ok", source: str = "api", **kw: Any) -> None:
    for _ in range(n):
        app.state.db.append_audit(source=source, token_id=None, token_name="bot", role="operator",
                                  action="runs.list", result=result, **kw)


def test_activity_pages_counts_and_outcomes(api: TestClient, app_instance: FastAPI) -> None:
    _audit(app_instance, 3, "ok")
    _audit(app_instance, 1, "noop:already")
    _audit(app_instance, 2, "denied:role", source="mcp")
    _audit(app_instance, 1, "unauthorized")
    _audit(app_instance, 1, "error:500", run_id="run_x", repo_name="app")
    page = api.get("/admin/api/activity").json()
    assert page["total"] == 8 and page["limit"] == 200 and page["offset"] == 0
    assert page["counts"] == {"allowed": 4, "blocked": 3, "other": 1, "api": 6, "mcp": 2}
    first = page["entries"][0]
    assert first["outcome"] == "other" and first["run_id"] == "run_x" and first["repo_name"] == "app"
    assert [e["id"] for e in page["entries"]] == sorted((e["id"] for e in page["entries"]), reverse=True)
    assert {e["result"]: e["outcome"] for e in page["entries"]} == {
        "ok": "allowed", "noop:already": "allowed", "denied:role": "blocked",
        "unauthorized": "blocked", "error:500": "other"}

    part = api.get("/admin/api/activity", params={"limit": 3, "offset": 2}).json()
    assert [e["id"] for e in part["entries"]] == [e["id"] for e in page["entries"][2:5]]
    assert part["total"] == 8 and part["limit"] == 3 and part["offset"] == 2
    for bad in ({"limit": 0}, {"limit": 1001}, {"offset": -1}, {"limit": "x"}):
        assert _error(api.get("/admin/api/activity", params=bad)) == (422, "invalid_request")


def test_activity_is_one_page_and_one_count_query(api: TestClient, app_instance: FastAPI) -> None:
    _audit(app_instance, 50)
    statements: list[str] = []
    db = app_instance.state.db
    original = db.connection

    def traced(*args: Any, **kwargs: Any):
        ctx = original(*args, **kwargs)
        conn = ctx.__enter__()
        conn.set_trace_callback(statements.append)

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, *exc):
                conn.set_trace_callback(None)
                return ctx.__exit__(*exc)
        return _Ctx()

    db.connection = traced
    try:
        assert api.get("/admin/api/activity").status_code == 200
    finally:
        db.connection = original
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 2, selects


# ---- Backup ----


def test_backup_status(api: TestClient, app_instance: FastAPI) -> None:
    data = api.get("/admin/api/backup").json()
    settings = app_instance.state.settings
    assert data["data_dir"] == str(settings.data_dir)
    assert data["db_bytes"] > 0 and data["busy"] is False
    assert "master key" in data["not_included"]
    assert data["key_id"] == app_instance.state.secret_box.key_fingerprint()[:16]
    assert data["key_from_env"] == bool(settings.master_key_env)
    if not settings.master_key_env:
        assert data["key_location"] == str(settings.data_dir / "master.key")
    lease = app_instance.state.backup_gate.try_start()
    try:
        assert api.get("/admin/api/backup").json()["busy"] is True
    finally:
        app_instance.state.backup_gate.finish(lease)


def test_the_backup_download_stays_a_form_post(api: TestClient) -> None:
    token = _session(api)
    resp = api.post("/backup/download", data={"csrf_token": token},
                    headers={"Origin": ORIGIN})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/gzip"
    assert "attachment" in resp.headers["content-disposition"]
    assert api.post("/backup/download", data={}, headers={"Origin": ORIGIN}).status_code == 403


# ---- GitHub ----


@pytest.fixture
def gh_app(tmp_path: Path) -> FastAPI:
    return make_app(tmp_path, FakeGitHub())


@pytest.fixture
def gh(gh_app: FastAPI):
    with TestClient(gh_app) as c:
        yield c


def test_github_tokens_are_never_returned_only_saved(gh: TestClient, gh_app: FastAPI) -> None:
    empty = gh.get("/admin/api/github").json()["settings"]
    assert empty["has_read_token"] is False and empty["has_status_token"] is False
    saved = _send(gh, "PUT", "/admin/api/github/settings",
                  {"read_token": GH_READ, "status_token": GH_STATUS,
                   "public_base_url": "https://ci.example.com/"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_read_token"] and saved.json()["has_status_token"]
    assert saved.json()["public_base_url"] == "https://ci.example.com"
    hook = _send(gh, "PUT", "/admin/api/github/webhook-settings", {"enabled": True, "secret": WEBHOOK})
    assert hook.status_code == 200 and hook.json()["has_webhook_secret"] and hook.json()["webhook_enabled"]
    for text in (saved.text, hook.text, _all_gets(gh)):
        for secret in (GH_READ, GH_STATUS, WEBHOOK):
            assert secret not in text
            assert secret[-12:] not in text

    # Blank keeps them.
    kept = _send(gh, "PUT", "/admin/api/github/settings", {"read_token": "", "status_token": "  "})
    assert kept.json()["has_read_token"] and kept.json()["has_status_token"]
    assert kept.json()["public_base_url"] == "https://ci.example.com"  # left out: kept
    hook = _send(gh, "PUT", "/admin/api/github/webhook-settings", {"enabled": False, "secret": ""})
    assert hook.json()["has_webhook_secret"] and not hook.json()["webhook_enabled"]
    box = gh_app.state.secret_box
    row = store.get_settings(gh_app.state.db)
    assert box.decrypt_str(row["encrypted_read_token"]) == GH_READ
    assert box.decrypt_str(row["encrypted_status_token"]) == GH_STATUS
    assert box.decrypt_str(row["encrypted_webhook_secret"]) == WEBHOOK

    # Remove one.
    cleared = _send(gh, "PUT", "/admin/api/github/settings", {"clear_read_token": True})
    assert not cleared.json()["has_read_token"] and cleared.json()["has_status_token"]


def test_github_errors_never_repeat_the_secrets(gh: TestClient) -> None:
    bad_token = _send(gh, "PUT", "/admin/api/github/settings", {"read_token": "sekrit with space"})
    assert bad_token.status_code == 422
    assert bad_token.json()["detail"] == "The pull request token must be a single token without spaces"
    assert "sekrit" not in bad_token.text
    short = _send(gh, "PUT", "/admin/api/github/webhook-settings", {"enabled": True, "secret": "sekrit"})
    assert short.status_code == 422 and "sekrit" not in short.text
    off = _send(gh, "PUT", "/admin/api/github/webhook-settings", {"enabled": True})
    assert off.json()["detail"] == "Set a webhook secret before turning the webhook on"
    wrong_type = _send(gh, "PUT", "/admin/api/github/settings", {"read_token": ["sekrit"]})
    assert _error(wrong_type) == (422, "invalid_request") and "sekrit" not in wrong_type.text
    url = _send(gh, "PUT", "/admin/api/github/settings", {"public_base_url": "ftp://sekrit.example"})
    assert url.status_code == 422 and "sekrit" not in url.text
    assert not gh.get("/admin/api/github").json()["settings"]["has_read_token"]


def test_github_repo_options(gh: TestClient, gh_app: FastAPI) -> None:
    repo = add_github_repo(gh_app, auto_run=False)
    other = gh_app.state.service.create_repo_admin(name="gitlab", git_url="https://gitlab.com/a/b.git",
                                                   credential_type="none")
    listed = {r["name"]: r for r in gh.get("/admin/api/github").json()["repos"]}
    assert listed["app"]["github_repo"] == "example/app" and listed["gitlab"]["github_repo"] is None
    saved = _send(gh, "PUT", f"/admin/api/github/repos/{repo['id']}",
                  {"pr_auto_run": True, "post_statuses": True})
    assert saved.json() == {"id": repo["id"], "name": "app", "github_repo": "example/app",
                            "pr_auto_run": True, "post_statuses": True}
    refused = _send(gh, "PUT", f"/admin/api/github/repos/{other['id']}",
                    {"pr_auto_run": True, "post_statuses": False})
    assert refused.status_code == 422 and "isn't a github.com repository" in refused.json()["detail"]
    assert _error(_send(gh, "PUT", "/admin/api/github/repos/999",
                        {"pr_auto_run": False, "post_statuses": False})) == (404, "not_found")
    assert _error(_send(gh, "PUT", f"/admin/api/github/repos/{repo['id']}",
                        {"pr_auto_run": "yes", "post_statuses": False})) == (422, "invalid_request")


async def _waiting_commit(app: FastAPI, head: str) -> dict[str, Any]:
    fake = FakeGitHub()
    app.state.github.client = fake.client()
    add_github_repo(app)
    await app.state.github.poll_once()  # baseline
    fake.pulls["example/app"] = [pull(9, head, head_repo="stranger/app", head_ref="<b>evil</b>")]
    await app.state.github.poll_once()
    rows = [c for c in store.list_pr_commits(app.state.db) if c["head_sha"] == head]
    assert rows and rows[0]["state"] == "awaiting_approval"
    return rows[0]


@pytest.mark.asyncio
async def test_fork_approval_records_the_approver(gh_app: FastAPI) -> None:
    commit = await _waiting_commit(gh_app, sha("fork"))
    with TestClient(gh_app) as client:
        page = client.get("/admin/api/github").json()
        assert [c["id"] for c in page["waiting"]] == [commit["id"]]
        waiting = page["waiting"][0]
        assert waiting["head_repo"] == "stranger/app" and waiting["head_ref"] == "<b>evil</b>"
        assert waiting["is_fork"] and waiting["pr_number"] == 9

        blank = _send(client, "POST", f"/admin/api/github/commits/{commit['id']}/approve",
                      {"approved_by": "   "})
        assert blank.json()["detail"] == "Enter your name (1 to 64 characters) to approve"
        assert pr_runs(gh_app) == []

        resp = _send(client, "POST", f"/admin/api/github/commits/{commit['id']}/approve",
                     {"approved_by": "  Carol   Admin "})
        assert resp.status_code == 200, resp.text
        run_id = resp.json()["run_id"]
        assert [r["id"] for r in pr_runs(gh_app)] == [run_id]
        assert pr_runs(gh_app)[0]["triggered_by"] == "github-fork-pr (approved by Carol Admin)"
        row = store.get_pr_commit(gh_app.state.db, commit["id"])
        assert row["approved_by"] == "Carol Admin" and row["approved_at"] and row["run_id"] == run_id

        page = client.get("/admin/api/github").json()
        assert page["waiting"] == []
        recent = next(c for c in page["recent"] if c["id"] == commit["id"])
        assert recent["state"] == "approved" and recent["approved_by"] == "Carol Admin"
        assert recent["run_id"] == run_id

        again = _send(client, "POST", f"/admin/api/github/commits/{commit['id']}/approve",
                      {"approved_by": "Dave"})
        assert again.status_code == 422 and "can't be approved" in again.json()["detail"]
        assert len(pr_runs(gh_app)) == 1


@pytest.mark.asyncio
async def test_fork_approval_needs_csrf_this_site_and_no_bearer_token(gh_app: FastAPI) -> None:
    commit = await _waiting_commit(gh_app, sha("csrf"))
    url = f"/admin/api/github/commits/{commit['id']}/approve"
    body = {"approved_by": "Mallory"}
    _, op_token = gh_app.state.service.create_token(name="op", role="operator")
    with TestClient(gh_app) as client:
        token = _session(client)
        attempts = [
            client.post(url, json=body, headers={"Origin": ORIGIN}),
            client.post(url, json=body, headers={"Origin": ORIGIN, "X-CSRF-Token": "forged"}),
            client.post(url, json=body, headers={"Origin": "https://evil.example",
                                                 "X-CSRF-Token": token}),
            client.post(url, json=body, headers={"Origin": "null", "X-CSRF-Token": token}),
            client.post(url, json=body, headers={"Origin": ORIGIN, "X-CSRF-Token": token,
                                                 "Authorization": f"Bearer {op_token}"}),
            # A form post from another site, as a hidden form would send it.
            client.post(url, data=body, headers={"Origin": "https://evil.example"}),
        ]
        codes = [_error(r) for r in attempts]
        assert codes == [(403, "csrf_invalid"), (403, "csrf_invalid"), (403, "origin_rejected"),
                         (403, "origin_rejected"), (403, "bearer_rejected"),
                         (403, "origin_rejected")]
    assert store.get_pr_commit(gh_app.state.db, commit["id"])["state"] == "awaiting_approval"
    assert store.get_pr_commit(gh_app.state.db, commit["id"])["approved_by"] is None
    assert pr_runs(gh_app) == []
    # And other computers can't approve without a password.
    with TestClient(gh_app, client=("10.1.2.3", 5000)) as outside:
        resp = outside.post(url, json=body, headers={"Origin": "http://testserver"})
        assert _error(resp) == (403, "access_refused")
    assert pr_runs(gh_app) == []


def test_approving_an_unknown_commit(gh: TestClient) -> None:
    resp = _send(gh, "POST", "/admin/api/github/commits/999/approve", {"approved_by": "Carol"})
    assert resp.status_code == 422
    assert resp.json()["detail"] == "That commit isn't waiting for approval"


# ---- Impact ----


def test_impact_period_and_settings(api: TestClient, app_instance: FastAPI) -> None:
    repo = app_instance.state.service.create_repo_admin(
        name="app", git_url="https://example.invalid/app.git", credential_type="none")
    data = api.get("/admin/api/impact").json()
    assert data["days"] == 30 and data["window_choices"] == [7, 30, 90, 365]
    assert data["repos"] == [{"id": repo["id"], "name": "app"}]
    assert data["cost"]["configured"] is False and data["cost"]["cost"] is None
    assert api.get("/admin/api/impact", params={"days": 7}).json()["days"] == 7
    assert api.get("/admin/api/impact", params={"days": 8}).json()["days"] == 30
    saved = _send(api, "PUT", "/admin/api/impact/settings?days=90",
                  {"rate_per_minute": "$0.008", "repo_ids": [repo["id"], 999]})
    assert saved.status_code == 200, saved.text
    assert saved.json()["days"] == 90
    cost = saved.json()["cost"]
    assert cost["configured"] and cost["rate_per_minute"] == 0.008 and cost["repo_ids"] == [repo["id"]]
    assert cost["cost"] == 0
    bad = _send(api, "PUT", "/admin/api/impact/settings", {"rate_per_minute": "sekrit"})
    assert bad.status_code == 422 and "sekrit" not in bad.text
    assert bad.json()["detail"] == "The rate must be a number of dollars per minute, or blank"
    off = _send(api, "PUT", "/admin/api/impact/settings", {"rate_per_minute": "", "repo_ids": []})
    assert off.json()["cost"]["rate_per_minute"] is None and off.json()["cost"]["configured"] is False


def test_saves_keep_every_field_they_leave_out(gh: TestClient, gh_app: FastAPI) -> None:
    """A page sends only what was changed, so a value changed elsewhere since the page loaded
    (another tab, another admin) is never overwritten by one the user didn't see."""
    _send(gh, "PUT", "/admin/api/github/settings", {"public_base_url": "https://ci.example.com"})
    hook = _send(gh, "PUT", "/admin/api/github/webhook-settings", {"enabled": True, "secret": WEBHOOK})
    assert hook.json()["webhook_enabled"]
    # A new status token alone keeps the link; null means the same.
    for body in ({"status_token": GH_STATUS}, {"public_base_url": None}):
        assert _send(gh, "PUT", "/admin/api/github/settings", body).json()["public_base_url"] == "https://ci.example.com"
    # Blank still removes it.
    assert _send(gh, "PUT", "/admin/api/github/settings", {"public_base_url": ""}).json()["public_base_url"] == ""
    # A new webhook secret alone keeps the webhook on.
    hook = _send(gh, "PUT", "/admin/api/github/webhook-settings", {"secret": WEBHOOK[::-1]})
    assert hook.status_code == 200 and hook.json()["webhook_enabled"]
    assert gh_app.state.secret_box.decrypt_str(store.get_settings(gh_app.state.db)["encrypted_webhook_secret"]) == WEBHOOK[::-1]
    assert not _send(gh, "PUT", "/admin/api/github/webhook-settings", {"enabled": False}).json()["webhook_enabled"]

    repo = add_github_repo(gh_app, auto_run=False)
    url = f"/admin/api/github/repos/{repo['id']}"
    assert _send(gh, "PUT", url, {"post_statuses": True}).json()["post_statuses"] is True
    both = _send(gh, "PUT", url, {"pr_auto_run": True}).json()
    assert (both["pr_auto_run"], both["post_statuses"]) == (True, True)
    assert _send(gh, "PUT", url, {}).json()["pr_auto_run"] is True
    assert _send(gh, "PUT", url, {"pr_auto_run": None, "post_statuses": False}).json() == {
        **both, "post_statuses": False}

    tid = _send(gh, "POST", "/admin/api/tokens", {"name": "t", "role": "operator", "max_active_runs": 3,
                                                  "queue_priority": 2}).json()["token"]["id"]
    q = f"/admin/api/tokens/{tid}/queue"
    one = _send(gh, "PUT", q, {"queue_priority": 7}).json()
    assert (one["max_active_runs"], one["queue_priority"]) == (3, 7)
    two = _send(gh, "PUT", q, {"max_active_runs": 9}).json()
    assert (two["max_active_runs"], two["queue_priority"]) == (9, 7)
    # An explicit null still means no limit; a null priority keeps it.
    three = _send(gh, "PUT", q, {"max_active_runs": None, "queue_priority": None}).json()
    assert (three["max_active_runs"], three["queue_priority"]) == (None, 7)


def test_impact_settings_keep_the_field_left_out(api: TestClient, app_instance: FastAPI) -> None:
    repo = app_instance.state.service.create_repo_admin(
        name="app", git_url="https://example.invalid/app.git", credential_type="none")
    _send(api, "PUT", "/admin/api/impact/settings", {"rate_per_minute": "0.008", "repo_ids": [repo["id"]]})
    # Ticking repositories keeps the rate, and changing the rate keeps the repositories.
    cost = _send(api, "PUT", "/admin/api/impact/settings", {"repo_ids": []}).json()["cost"]
    assert (cost["rate_per_minute"], cost["repo_ids"]) == (0.008, [])
    cost = _send(api, "PUT", "/admin/api/impact/settings", {"repo_ids": [repo["id"]]}).json()["cost"]
    cost = _send(api, "PUT", "/admin/api/impact/settings", {"rate_per_minute": "0.016"}).json()["cost"]
    assert (cost["rate_per_minute"], cost["repo_ids"]) == (0.016, [repo["id"]])
    cost = _send(api, "PUT", "/admin/api/impact/settings", {"rate_per_minute": None, "repo_ids": None}).json()["cost"]
    assert (cost["rate_per_minute"], cost["repo_ids"]) == (0.016, [repo["id"]])
    # A bad rate changes nothing, even with repositories.
    assert _send(api, "PUT", "/admin/api/impact/settings", {"rate_per_minute": "x", "repo_ids": []}).status_code == 422
    assert api.get("/admin/api/impact").json()["cost"]["repo_ids"] == [repo["id"]]


def test_impact_answers_what_its_model_declares(api: TestClient, app_instance: FastAPI) -> None:
    from act_ci.admin_api_admin_models import AdminImpact

    AdminImpact.model_validate(api.get("/admin/api/impact").json())


def test_responses_have_no_credentials_of_repos(api: TestClient, app_instance: FastAPI) -> None:
    app_instance.state.service.create_repo_admin(
        name="app", git_url="https://example.invalid/app.git", credential_type="token",
        credential_value="sekrit-repo-credential", secrets_dict={"API_KEY": "sekrit-repo-secret"})
    text = _all_gets(api)
    assert "sekrit" not in text and "encrypted" not in text


def test_api_error_details_are_plain_text(api: TestClient) -> None:
    # ApiError details from the service are shown as the message.
    resp = _send(api, "POST", "/admin/api/tokens", {"name": "", "role": "viewer"})
    assert resp.json() == {"detail": "Token name must be 1–128 characters", "code": "invalid_request"}
    assert re.match(r"^application/json", resp.headers["content-type"])
    assert json.loads(resp.text)
