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

from act_ci.admin_api import HIDDEN, new_admin_api_router, route_inputs, safe_loc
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
        await anyio.sleep(0.001)  # a real client's body arrives over time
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


def test_root_path_api_v1_validation_errors_still_check_the_token(test_settings: Settings) -> None:
    secret = "hunter2-submitted-value"
    with _root_client(_app(test_settings)) as c:
        resp = c.post("/u/api/v1/runs", json={"repo": 1, "ref": {"x": secret}})
    assert resp.status_code == 401
    assert secret not in resp.text


def test_root_path_assets_and_health_need_no_login(test_settings: Settings) -> None:
    with _root_client(_app(test_settings, password=True)) as c:
        assert c.get("/u/healthz").status_code == 200
        login = c.get("/u/login", follow_redirects=False)
        assert login.status_code == 200, login.headers.get("location")


# ---- Union member names and tags stay out of validation error locations ----
# Pydantic adds one for each member it tried ("int", "_Cat", a tag): it tells the value's type or
# shape, so it's left out, while field names and list indexes stay and dict keys stay hidden.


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
    lists: list[_Cat | _Dog] = []
    keyed: dict[Annotated[str, Field(min_length=5)], int] = {}


LABELS = {"int", "bool", "list[int]", "cat", "dog", "_Cat", "_Dog", "feline", "canine",
          "constrained-int", "str", "function-after", "tagged-union"}


@pytest.fixture
def pets(test_settings: Settings) -> Iterator[TestClient]:
    app = _app(test_settings)
    router = new_admin_api_router()

    @router.post("/test/pets")
    def post_pets(request: Request, body: _Pets, limit: int = 1) -> dict[str, str]:
        app.state.pets_route = request.scope["route"]
        return {"ok": "yes"}

    app.include_router(router)
    with TestClient(app) as c:
        yield c


def _locs(client: TestClient, body: dict[str, Any], query: str = "") -> set[tuple[str, ...]]:
    resp = client.post(f"/admin/api/test/pets{query}", json=body,
                       headers={"Origin": ORIGIN, CSRF_HEADER: _token(client)})
    assert resp.status_code == 422, resp.text
    return {tuple(f["loc"]) for f in resp.json()["fields"]}


@pytest.mark.parametrize(("body", "expected"), [
    ({"flag": "x"}, {("body", "flag")}),
    ({"either": "x"}, {("body", "either")}),
    ({"either": ["x"]}, {("body", "either"), ("body", "either", "0")}),
    ({"pet": {"kind": "cat", "meows": "x"}}, {("body", "pet", "meows")}),
    ({"pet": {"kind": "cow"}}, {("body", "pet")}),
    ({"plain": {"kind": "cow"}},
     {("body", "plain", "kind"), ("body", "plain", "meows"), ("body", "plain", "barks")}),
    ({"tagged": {"meows": "x"}}, {("body", "tagged", "kind"), ("body", "tagged", "meows")}),
    ({"positive": []}, {("body", "positive")}),
    ({"lists": [{"kind": "cat", "meows": 1}, {"kind": "dog", "barks": "x"}]},
     {("body", "lists", "1", "kind"), ("body", "lists", "1", "meows"),
      ("body", "lists", "1", "barks")}),
])
def test_union_members_and_tags_stay_out_of_locations(pets: TestClient, body: dict[str, Any],
                                                     expected: set[tuple[str, ...]]) -> None:
    locs = _locs(pets, body)
    assert locs == expected, locs
    assert not any(part in LABELS for loc in locs for part in loc), locs


def test_submitted_keys_stay_hidden_next_to_unions(pets: TestClient) -> None:
    secret = "hunter2-label-key"
    locs = _locs(pets, {"labels": {secret: "x"}, "flag": "x"})
    assert locs == {("body", "labels", HIDDEN), ("body", "flag")}


def test_a_key_that_fails_its_own_check_stays_hidden(pets: TestClient) -> None:
    locs = _locs(pets, {"keyed": {"abc": 1}})
    assert locs == {("body", "keyed", HIDDEN, "[key]")}


def test_query_parameters_keep_their_names(pets: TestClient) -> None:
    assert _locs(pets, {}, "?limit=many") == {("query", "limit")}


def test_route_inputs_are_cached(pets: TestClient) -> None:
    ok = pets.post("/admin/api/test/pets", json={},
                   headers={"Origin": ORIGIN, CSRF_HEADER: _token(pets)})
    assert ok.status_code == 200, ok.text
    route = pets.app.state.pets_route
    inputs = route_inputs(route)
    assert route_inputs(route) is inputs
    assert inputs.body is _Pets
    assert "limit" in inputs.params["query"]


def test_locations_without_a_route_keep_only_sources_and_indexes() -> None:
    assert safe_loc(("body", "name", 0, "x")) == ["body", HIDDEN, "0", HIDDEN]
    assert safe_loc(("weird", 1)) == [HIDDEN, "1"]
    assert safe_loc(()) == []
