"""A small /admin/api client for Level 1 tests: the signed-in admin (this computer, no password)
with the CSRF token from ``GET /admin/api/session``, as the React app sends it."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from act_ci.admin_auth import CSRF_HEADER

ORIGIN = "http://testserver"


class AdminApi:
    def __init__(self, client: TestClient) -> None:
        self.client = client
        resp = client.get("/admin/api/session")
        assert resp.status_code == 200, resp.text
        self.csrf = resp.json()["csrf_token"]

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.client.get("/admin/api" + path, **kwargs)

    def send(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        csrf: bool = True,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """A changing request. ``csrf=False`` leaves the CSRF header out."""
        sent = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
        if csrf:
            sent[CSRF_HEADER] = self.csrf
        sent.update(headers or {})
        if body is None:
            return self.client.request(method, "/admin/api" + path, headers=sent)
        return self.client.request(method, "/admin/api" + path, headers=sent, json=body)

    def repo(self, name: str) -> dict[str, Any]:
        """The repository as ``GET /admin/api/repos`` lists it."""
        resp = self.get("/repos")
        assert resp.status_code == 200, resp.text
        [repo] = [r for r in resp.json()["repos"] if r["name"] == name]
        return repo
