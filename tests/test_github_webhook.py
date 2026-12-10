"""ACT-4: start PR runs from GitHub webhooks (opt-in). Fake payloads only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import github, github_store as store
from act_ci.github import verify_webhook_signature
from act_ci.models import ValidationApiError
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pr_runs, pull, sha, sign
from tests.spa_build import serve_fake_build

SECRET = "webhook-secret-0123456789abcdef"
URL = "/api/v1/github/webhook"


def _event(action: str, head: str, number: int = 4, **kwargs) -> bytes:
    pr = pull(number, head, **kwargs)
    return json.dumps(
        {"action": action, "number": number, "pull_request": pr,
         "repository": {"full_name": "example/app", "id": 1000}}
    ).encode()


def _post(client: TestClient, body: bytes, *, event: str = "pull_request",
          delivery: str | None = "d-1", secret: str = SECRET, signature: str | None = None):
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": signature if signature is not None else sign(secret, body),
    }
    if delivery:
        headers["X-GitHub-Delivery"] = delivery
    return client.post(URL, content=body, headers=headers)


def _enabled_app(tmp_path: Path, fake: FakeGitHub | None = None):
    app = make_app(tmp_path, fake or FakeGitHub())
    add_github_repo(app)
    app.state.github.save_webhook_admin(enabled=True, secret=SECRET)
    return app


def test_signature_check() -> None:
    body = b'{"a": 1}'
    assert verify_webhook_signature(SECRET, body, sign(SECRET, body))
    assert not verify_webhook_signature(SECRET, body, sign("other-secret-0123456789", body))
    assert not verify_webhook_signature(SECRET, body + b" ", sign(SECRET, body))
    assert not verify_webhook_signature(SECRET, body, sign(SECRET, body).replace("sha256=", "sha1="))
    assert not verify_webhook_signature(SECRET, body, None)
    assert not verify_webhook_signature("", body, sign("", body))
    assert not verify_webhook_signature(SECRET, body, "sha256=é")


def test_signature_uses_a_constant_time_comparison(monkeypatch) -> None:
    calls = []
    real = github.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(github.hmac, "compare_digest", spy)
    body = b"{}"
    assert verify_webhook_signature(SECRET, body, sign(SECRET, body))
    assert len(calls) == 1


def test_webhook_is_off_by_default_and_needs_a_secret(tmp_path: Path) -> None:
    app = make_app(tmp_path, FakeGitHub())
    add_github_repo(app)
    body = _event("opened", sha("a"))
    with TestClient(app) as client:
        before = app.state.db.count_audit_logs()
        resp = _post(client, body)
        assert resp.status_code == 404
        assert resp.json() == {"detail": "Not Found"}
        # Not audited while off: anyone could fill the audit log (ACT-4).
        assert app.state.db.count_audit_logs() == before
    assert pr_runs(app) == []

    with pytest.raises(ValidationApiError):
        app.state.github.save_webhook_admin(enabled=True)
    with pytest.raises(ValidationApiError):
        app.state.github.save_webhook_admin(enabled=True, secret="short")
    app.state.github.save_webhook_admin(enabled=True, secret=SECRET)
    # Turning it off again keeps the secret but closes the endpoint.
    app.state.github.save_webhook_admin(enabled=False)
    with TestClient(app) as client:
        assert _post(client, body).status_code == 404


def test_bad_signatures_are_refused_and_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from act_ci import github_routes

    clock = [1000.0]
    monkeypatch.setattr(github_routes.time, "monotonic", lambda: clock[0])
    app = _enabled_app(tmp_path)
    body = _event("opened", sha("a"))
    with TestClient(app) as client:
        assert _post(client, body, signature="").status_code == 401
        assert _post(client, body, secret="wrong-secret-0123456789").status_code == 401
        tampered = body.replace(b'"opened"', b'"reopened"')
        assert _post(client, tampered, signature=sign(SECRET, body)).status_code == 401
        # Refused requests are audited at most once a minute, with how many more there were.
        clock[0] += 61
        assert _post(client, body, signature="").status_code == 401
    assert pr_runs(app) == []
    results = [e["result"] for e in app.state.db.list_audit_logs() if e["action"] == "github.webhook"]
    assert sorted(results) == [
        "unauthorized:bad_signature",
        "unauthorized:bad_signature (+2 more not logged)",
    ]


def test_signed_events_start_runs_once(tmp_path: Path) -> None:
    app = _enabled_app(tmp_path)
    with TestClient(app) as client:
        ping = _post(client, b'{"zen": "hi"}', event="ping", delivery="ping-1")
        assert ping.status_code == 200 and ping.json()["result"] == "pong"

        body = _event("opened", sha("a"))
        resp = _post(client, body, delivery="d-1")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "result": "ok"}
        runs = pr_runs(app)
        assert len(runs) == 1 and runs[0]["requested_ref"] == sha("a")
        assert runs[0]["run_group"] == "pr-4"
        assert runs[0]["triggered_by"] == "github-pr (webhook)"

        # GitHub redelivering the same event.
        assert _post(client, body, delivery="d-1").json()["result"] == "duplicate_delivery"
        # A different delivery for the same commit.
        assert _post(client, _event("synchronize", sha("a")), delivery="d-2").status_code == 200
        assert len(pr_runs(app)) == 1

        # A new commit replaces the old run, like a check would.
        _post(client, _event("synchronize", sha("b")), delivery="d-3")
        runs = {r["requested_ref"]: r for r in pr_runs(app)}
        assert runs[sha("a")]["status"] == "cancelled"
        assert runs[sha("b")]["status"] == "queued"

        # Events Act-CI doesn't use are accepted and ignored.
        assert _post(client, b"{}", event="push", delivery="d-4").json()["result"] == "ignored_event"
        labeled = _event("labeled", sha("c"))
        assert _post(client, labeled, delivery="d-5").status_code == 200
        assert len(pr_runs(app)) == 2


@pytest.mark.asyncio
async def test_a_commit_found_by_webhook_and_check_runs_once(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = _enabled_app(tmp_path, fake)
    await app.state.github.poll_once()  # baseline, no open PRs
    with TestClient(app) as client:
        _post(client, _event("opened", sha("both")), delivery="w-1")
    fake.pulls["example/app"] = [pull(4, sha("both"))]
    await app.state.github.poll_once()
    assert len(pr_runs(app)) == 1

    # And the other way round: found by a check first, then a webhook arrives.
    fake.pulls["example/app"] = [pull(4, sha("both")), pull(5, sha("poll-first"))]
    await app.state.github.poll_once()
    with TestClient(app) as client:
        _post(client, _event("synchronize", sha("poll-first"), number=5), delivery="w-2")
    assert len(pr_runs(app)) == 2


def test_fork_events_wait_for_approval(tmp_path: Path) -> None:
    app = _enabled_app(tmp_path)
    with TestClient(app) as client:
        _post(client, _event("opened", sha("fork"), head_repo="stranger/app"), delivery="f-1")
        _post(client, _event("synchronize", sha("fork2"), head_repo=""), delivery="f-2")
    assert pr_runs(app) == []
    waiting = store.list_pr_commits(app.state.db, states=("awaiting_approval",))
    assert [c["head_sha"] for c in waiting] == [sha("fork2")]

    with TestClient(app) as client:
        _post(client, _event("closed", sha("fork2")), delivery="f-3")
    assert store.list_pr_commits(app.state.db, states=("awaiting_approval",)) == []


def test_repositories_without_auto_runs_are_ignored(tmp_path: Path) -> None:
    app = make_app(tmp_path, FakeGitHub())
    add_github_repo(app, auto_run=False)
    app.state.github.save_webhook_admin(enabled=True, secret=SECRET)
    with TestClient(app) as client:
        resp = _post(client, _event("opened", sha("a")))
    assert resp.json()["result"] == "repository_not_enabled"
    assert pr_runs(app) == []


def test_large_or_malformed_bodies_are_refused(tmp_path: Path) -> None:
    app = _enabled_app(tmp_path)
    with TestClient(app) as client:
        big = b"{" + b" " * (5 * 1024 * 1024 + 10) + b"}"
        assert _post(client, big).status_code == 413
        resp = _post(client, b"not json", delivery="m-1")
        assert resp.status_code == 200 and resp.json()["result"] == "invalid_payload"
        resp = _post(client, json.dumps({"action": "opened", "repository": {"full_name": "example/app"},
                                         "pull_request": {"number": 1}}).encode(), delivery="m-2")
        assert resp.json()["result"] == "invalid_payload"
    assert pr_runs(app) == []


def test_turning_the_webhook_on_opens_nothing_else(tmp_path: Path) -> None:
    app = _enabled_app(tmp_path)
    serve_fake_build(app, tmp_path / "spa")
    run_id = None
    with TestClient(app) as client:
        _post(client, _event("opened", sha("a")))
        run_id = pr_runs(app)[0]["id"]
    # A computer elsewhere (as GitHub, or anything behind a tunnel) reaches only the webhook.
    with TestClient(app, client=("140.82.112.1", 443)) as outside:
        assert outside.get("/api/v1/repos").status_code == 401
        assert outside.get(f"/api/v1/runs/{run_id}").status_code == 401
        assert outside.post("/api/v1/runs", json={"repo": "app"}).status_code == 401
        signed = {"X-Hub-Signature-256": sign(SECRET, b"{}")}
        assert outside.get("/api/v1/repos", headers=signed).status_code == 401
        for path in ("/", "/runs", f"/runs/{run_id}", "/github", "/repos", "/tokens"):
            assert outside.get(path).status_code == 403, path
        for path in ("/session", "/shell", "/runs", f"/runs/{run_id}", "/github", "/repos",
                     "/tokens"):
            assert outside.get("/admin/api" + path).status_code == 403, path
        assert outside.post("/admin/api/runs", json={"repo": "app"}).status_code == 403
        assert outside.get(URL).status_code == 405
        assert outside.post(URL + "/extra", content=b"{}").status_code == 404
        # Its answer never includes run details.
        resp = _post(outside, _event("synchronize", sha("b")), delivery="o-1")
        assert resp.status_code == 200
        assert "run_" not in resp.text
