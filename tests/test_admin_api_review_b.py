"""Fixes from the second review of the admin API foundation (ACT-46): a body past the cap ends
quietly as a disconnect, ``root_path`` doesn't hide ``/admin/api`` from its checks, and validation
error locations keep the names of a model's union members and tags."""

from __future__ import annotations

import json
from typing import Annotated, Any, Iterator, Literal, Union

import anyio
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel, Discriminator, Field, Tag

from act_ci.admin_api import HIDDEN, declared_names, new_admin_api_router
from act_ci.admin_auth import CSRF_HEADER
from act_ci.config import Settings
from tests.test_admin_api_foundation import ORIGIN, _app, _token
from tests.test_admin_api_hardening import _csrf_headers, _scope

CHUNK = 64 * 1024


async def _call(app: FastAPI, scope: dict[str, Any], chunks: Iterator[bytes]) -> list[dict[str, Any]]:
    """Runs one request through the app with a streamed body. Returns what the app sent; fails
    if the app raises (the server would log a traceback)."""
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        piece = next(chunks, None)
        if piece is None:
            await anyio.sleep_forever()  # a client that waits for the answer
        return {"type": "http.request", "body": piece, "more_body": True}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    with anyio.fail_after(10):
        await app(scope, receive, send)
    return sent


def _route_scope(app: FastAPI, path: str, **extra: Any) -> dict[str, Any]:
    return {**_scope(_csrf_headers(app)), "path": path, "raw_path": path.encode(), **extra}


# ---- A body past the cap ends as a disconnect, never an exception ----


@pytest.fixture
def stream_app(test_settings: Settings) -> FastAPI:
    app = _app(test_settings)
    router = new_admin_api_router()

    @router.post("/test/stream")
    async def stream() -> StreamingResponse:
        # Starlette listens to `receive` for a disconnect while this streams, reading the body.
        async def pieces() -> Any:
            yield b"start "
            await anyio.sleep(30)
            yield b"never"

        return StreamingResponse(pieces(), media_type="text/plain")

    @router.post("/test/raw")
    async def raw(request: Request) -> dict[str, int]:
        return {"read": len(await request.body())}

    app.include_router(router)
    return app


async def test_a_streaming_route_reading_past_the_cap_ends_without_an_exception(
        stream_app: FastAPI) -> None:
    sent = await _call(stream_app, _route_scope(stream_app, "/admin/api/test/stream"),
                       iter(lambda: b" " * CHUNK, None))
    assert sent[0]["type"] == "http.response.start"
    # The answer had started (200), so it can't become 413; it's ended properly instead.
    assert sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert b"never" not in b"".join(m.get("body", b"") for m in sent)


async def test_a_route_reading_the_whole_body_past_the_cap_still_answers_413(
        stream_app: FastAPI) -> None:
    sent = await _call(stream_app, _route_scope(stream_app, "/admin/api/test/raw"),
                       iter(lambda: b" " * CHUNK, None))
    assert sent[0]["status"] == 413
    body = json.loads(b"".join(m.get("body", b"") for m in sent[1:]))
    assert body["code"] == "too_large"


async def test_a_json_body_past_the_cap_still_answers_413(stream_app: FastAPI) -> None:
    sent = await _call(stream_app, _route_scope(stream_app, "/admin/api/test/echo"),
                       iter(lambda: b" " * CHUNK, None))
    assert sent[0]["status"] == 413
    assert stream_app.state.test_calls == []


# ---- root_path: the checks see the route's path, as the router does ----


def _root_client(app: FastAPI) -> TestClient:
    return TestClient(app, root_path="/u")


def test_root_path_signed_out_gets_the_admin_api_json_and_headers(test_settings: Settings) -> None:
    with _root_client(_app(test_settings, password=True)) as c:
        resp = c.get("/u/admin/api/shell", follow_redirects=False)
    assert resp.status_code == 401
    assert resp.json()["code"] == "login_required"
    assert resp.headers["cache-control"] == "no-store"
    assert "www-authenticate" not in resp.headers


def test_root_path_unknown_urls_and_bad_bodies_get_admin_api_errors(test_settings: Settings) -> None:
    app = _app(test_settings)
    with _root_client(app) as c:
        token = c.get("/u/admin/api/session").json()["csrf_token"]
        missing = c.get("/u/admin/api/nothing-here")
        assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
        assert missing.headers["cache-control"] == "no-store"
        bad = c.post("/u/admin/api/test/echo", json={"items": "nope"},
                     headers={"Origin": ORIGIN, CSRF_HEADER: token})
        assert (bad.status_code, bad.json()["code"]) == (422, "invalid_request")
        cross = c.post("/u/admin/api/test/echo", json={"items": []},
                       headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
        assert (cross.status_code, cross.json()["code"]) == (403, "origin_rejected")
        slash = c.post("/u/admin/api/test/echo/", json={"items": []},
                       headers={"Origin": ORIGIN, CSRF_HEADER: token})
        assert (slash.status_code, slash.json()["code"]) == (404, "not_found")
    assert app.state.test_calls == []


async def test_root_path_bodies_are_capped_too(stream_app: FastAPI) -> None:
    scope = _route_scope(stream_app, "/u/admin/api/test/echo", root_path="/u")
    sent = await _call(stream_app, scope, iter(lambda: b" " * CHUNK, None))
    assert sent[0]["status"] == 413
    headers = dict(sent[0]["headers"])
    assert headers[b"cache-control"] == b"no-store"


def test_root_path_assets_and_health_need_no_login(test_settings: Settings) -> None:
    with _root_client(_app(test_settings, password=True)) as c:
        assert c.get("/u/healthz").status_code == 200
        login = c.get("/u/login", follow_redirects=False)
        assert login.status_code == 200, login.headers.get("location")


# ---- Union member names and tags stay in validation error locations ----


class _Cat(BaseModel):
    kind: Literal["cat"]
    meows: int


class _Dog(BaseModel):
    kind: Literal["dog"]
    barks: int


class _Pets(BaseModel):
    flag: int | bool = 0
    either: int | list[int] = 0
    pet: Annotated[Union[_Cat, _Dog], Field(discriminator="kind")] | None = None
    plain: _Cat | _Dog | None = None
    tagged: Annotated[
        Union[Annotated[_Cat, Tag("feline")], Annotated[_Dog, Tag("canine")]],
        Discriminator(lambda value: "feline"),
    ] | None = None
    positive: Annotated[int, Field(gt=0)] | str = 1
    labels: dict[str, int] = {}


@pytest.fixture
def pets(test_settings: Settings) -> Iterator[TestClient]:
    app = _app(test_settings)
    router = new_admin_api_router()

    @router.post("/test/pets")
    def post_pets(body: _Pets) -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(router)
    with TestClient(app) as c:
        yield c


def _locs(client: TestClient, body: dict[str, Any]) -> set[tuple[str, ...]]:
    resp = client.post("/admin/api/test/pets", json=body,
                       headers={"Origin": ORIGIN, CSRF_HEADER: _token(client)})
    assert resp.status_code == 422, resp.text
    return {tuple(f["loc"]) for f in resp.json()["fields"]}


@pytest.mark.parametrize(("body", "expected"), [
    ({"flag": "x"}, {("body", "flag", "int"), ("body", "flag", "bool")}),
    ({"either": "x"}, {("body", "either", "int"), ("body", "either", "list[int]")}),
    ({"pet": {"kind": "cat", "meows": "x"}}, {("body", "pet", "cat", "meows")}),
    ({"plain": {"kind": "cow"}}, {("body", "plain", "_Cat", "kind"), ("body", "plain", "_Dog", "barks")}),
    ({"tagged": {"meows": "x"}}, {("body", "tagged", "feline", "kind"), ("body", "tagged", "feline", "meows")}),
    ({"positive": []}, {("body", "positive", "constrained-int"), ("body", "positive", "str")}),
])
def test_union_members_and_tags_stay_in_locations(pets: TestClient, body: dict[str, Any],
                                                  expected: set[tuple[str, ...]]) -> None:
    locs = _locs(pets, body)
    assert expected <= locs, locs
    assert not any(HIDDEN in loc for loc in locs), locs


def test_submitted_keys_stay_hidden_next_to_unions(pets: TestClient) -> None:
    secret = "hunter2-label-key"
    locs = _locs(pets, {"labels": {secret: "x"}, "flag": "x"})
    assert ("body", "labels", HIDDEN) in locs
    assert not any(secret in part for loc in locs for part in loc)


def test_declared_names_include_union_labels_and_are_cached(pets: TestClient) -> None:
    route = next(r for r in pets.app.routes if getattr(r, "path", "") == "/admin/api/test/pets")
    names = declared_names(route)
    assert {"int", "bool", "list[int]", "cat", "dog", "_Cat", "_Dog", "feline", "canine"} <= names
    assert declared_names(route) is names
