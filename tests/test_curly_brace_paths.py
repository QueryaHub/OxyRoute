"""issue #273: FastAPI-style ``{param}`` path segments auto-convert to matchit ``:param``.

Registering ``/items/{item_id}`` must behave exactly like ``/items/:item_id`` —
including parameter coercion, OpenAPI path generation, ``APIRouter`` recording and
``include_router`` prefix joins. Literal braces that are not a plain parameter name
(``{}``, ``{1abc}``) stay untouched, and the conversion is idempotent.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from oxyroute import APIRouter, App, WebSocket
from oxyroute.router import normalize_path_params
from oxyroute.testing import TestClient


def test_normalize_path_params_unit() -> None:
    # Plain parameter names convert.
    assert normalize_path_params("/items/{item_id}") == "/items/:item_id"
    assert (
        normalize_path_params("/users/{user_id}/posts/{post_id}")
        == "/users/:user_id/posts/:post_id"
    )
    assert normalize_path_params("/{name}") == "/:name"
    assert normalize_path_params("/a/{_x1}") == "/a/:_x1"

    # Literal braces that do not look like a parameter name stay untouched.
    assert normalize_path_params("/x/{1abc}") == "/x/{1abc}"
    assert normalize_path_params("/y/{}") == "/y/{}"
    assert normalize_path_params("/z/{item-id}") == "/z/{item-id}"

    # Already-converted (and wildcard) paths are unaffected — conversion is idempotent.
    assert normalize_path_params("/items/:id") == "/items/:id"
    assert normalize_path_params("/files/*rest") == "/files/*rest"
    once = normalize_path_params("/items/{id}")
    assert normalize_path_params(once) == once == "/items/:id"


def test_brace_route_matches_and_coerces() -> None:
    app = App()

    @app.get("/items/{item_id}")
    def get_item(item_id: object):
        return {"item_id": item_id, "type": type(item_id).__name__}

    with TestClient(app) as client:
        resp = client.get("/items/42")
        assert resp.status_code == 200
        assert resp.json() == {"item_id": 42, "type": "int"}

        resp = client.get("/items/3.14")
        assert resp.status_code == 200
        assert resp.json() == {"item_id": 3.14, "type": "float"}

        resp = client.get("/items/abc")
        assert resp.status_code == 200
        assert resp.json() == {"item_id": "abc", "type": "str"}


def test_colon_syntax_identical_behaviour() -> None:
    app = App()

    @app.get("/items/:item_id")
    def get_item(item_id: object):
        return {"item_id": item_id, "type": type(item_id).__name__}

    with TestClient(app) as client:
        resp = client.get("/items/42")
        assert resp.status_code == 200
        assert resp.json() == {"item_id": 42, "type": "int"}


def test_duplicate_brace_and_colon_spellings_rejected() -> None:
    """Both spellings normalize to the same matchit path — the second registration is
    a duplicate, exactly like registering the same path twice."""
    app = App()

    @app.get("/items/:id")
    def by_colon(id: object) -> str:
        return "colon"

    with pytest.raises(ValueError):

        @app.get("/items/{id}")
        def by_brace(id: object) -> str:
            return "brace"


def test_wildcard_route_unaffected() -> None:
    app = App()

    @app.get("/files/{name}/*rest")
    def get_file(name: str, rest):
        return {"name": name, "rest": rest, "type": type(rest).__name__}

    with TestClient(app) as client:
        resp = client.get("/files/docs/readme.txt")
        assert resp.status_code == 200
        assert resp.json() == {"name": "docs", "rest": "readme.txt", "type": "str"}


def test_literal_braces_stay_literal() -> None:
    app = App()

    @app.get("/x/{1abc}")
    def x() -> str:
        return "x"

    @app.get("/y/{}")
    def y() -> str:
        return "y"

    with TestClient(app) as client:
        assert client.get("/x/{1abc}").status_code == 200
        assert client.get("/y/{}").status_code == 200
        # Not registered as parameters — the bare prefix does not match.
        assert client.get("/x/anything").status_code == 404


def test_api_router_stores_converted_path() -> None:
    r = APIRouter()

    @r.get("/items/{item_id}")
    def get_item(item_id: object) -> str:
        return str(item_id)

    assert [m for m, _, _, _ in r._routes] == ["GET"]
    assert r._routes[0][1] == "/items/:item_id"


def test_include_router_with_brace_prefix() -> None:
    r = APIRouter()

    @r.get("/items/{item_id}")
    def get_item(item_id: object, version: str):
        return {"item_id": item_id, "type": type(item_id).__name__, "version": version}

    app = App()
    app.include_router(r, prefix="/api/{version}")

    @app.get("/health/{check}")
    def health(check: object) -> str:
        return str(check)

    with TestClient(app) as client:
        resp = client.get("/api/v1/items/42")
        assert resp.status_code == 200
        assert resp.json() == {"item_id": 42, "type": "int", "version": "v1"}

        resp = client.get("/health/live")
        assert resp.status_code == 200
        assert resp.text == "live"


def test_nested_router_brace_paths() -> None:
    child = APIRouter()

    @child.get("/posts/{post_id}")
    def get_post(post_id: object, user_id: str) -> str:
        return f"{user_id}/{post_id}"

    parent = APIRouter()
    parent.include_router(child, prefix="/users/{user_id}")

    app = App()
    app.include_router(parent, prefix="/api")

    with TestClient(app) as client:
        resp = client.get("/api/users/7/posts/9")
        assert resp.status_code == 200
        assert resp.text == "7/9"


def test_openapi_spec_shows_converted_path() -> None:
    app = App()

    @app.get("/items/{item_id}")
    def get_item(item_id: object) -> str:
        return str(item_id)

    doc = json.loads(app.openapi_json())
    assert "/items/{item_id}" in doc["paths"]
    params = doc["paths"]["/items/{item_id}"]["get"]["parameters"]
    assert {
        "name": "item_id",
        "in": "path",
        "required": True,
        "schema": {"type": "string"},
    } in params


class _MockTransport:
    async def receive(self) -> Any:
        raise AssertionError("no frames expected")

    async def send_str(self, data: str) -> None:
        pass

    async def send_bytes(self, data: bytes) -> None:
        pass


class _MockProtocol:
    async def accept(self) -> _MockTransport:
        return _MockTransport()

    def close(self, status: int | None) -> tuple[int, bool]:
        return (int(status or 1000), True)


def test_websocket_curly_brace_path() -> None:
    app = App()
    seen: list[Any] = []

    @app.websocket("/ws/{room}")
    async def ws_handler(ws: WebSocket) -> None:
        seen.append(ws.path_params.get("room"))
        await ws.accept()
        await ws.close()

    scope = SimpleNamespace(
        proto="websocket",
        path="/ws/lobby",
        method="GET",
        query_string="",
        http_version="1.1",
        rsgi_version="1.5",
        server="127.0.0.1:8000",
        client="127.0.0.1:1234",
        scheme="http",
        authority=None,
        headers={},
    )

    # ``pyo3-async-runtimes`` needs an active loop *at the moment* the Rust side
    # bridges the future — invoke ``handle_rsgi`` from inside a coroutine.
    async def _drive() -> None:
        await app.handle_rsgi(scope, _MockProtocol())

    asyncio.run(_drive())
    assert seen == ["lobby"]
