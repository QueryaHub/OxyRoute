"""Extra App wrapper branch coverage."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest
from oxyroute.app import (
    App,
    Depends,
    _norm_dependencies,
    _norm_extra_openapi_params,
    _norm_query_params_mapping,
    _norm_single_param,
    _unwrap_dep,
)


def test_depends_and_unwrap_helpers() -> None:
    def dep() -> int:
        return 1

    d = Depends(dep)
    assert _unwrap_dep(d) is dep
    assert _unwrap_dep(dep) is dep
    assert _norm_dependencies(None) is None
    assert _norm_dependencies([]) is None
    norm = _norm_dependencies([("x", d)])
    assert norm is not None
    assert norm[0][0] == "x"
    assert norm[0][1] is dep


def test_app_freeze_and_base_rsgi_noops() -> None:
    app = App()
    app.freeze()
    assert asyncio.run(app.__rsgi_init__()) is None
    assert asyncio.run(app.__rsgi_del__()) is None


def test_put_and_delete_decorators_register_routes() -> None:
    app = App()

    @app.put("/u")
    def upd() -> str:
        return "ok"

    @app.delete("/u")
    def rem() -> str:
        return "ok"

    assert upd() == "ok"
    assert rem() == "ok"


def test_rsgi_forwarder_methods_exist() -> None:
    app = App()
    assert callable(app.handle_rsgi)
    assert callable(app.__rsgi__)


def test_norm_single_param_string_spec() -> None:
    assert _norm_single_param("q", "query") == {
        "name": "q",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
    }
    assert _norm_single_param("X-Trace", "header")["in"] == "header"


def test_norm_single_param_dict_spec_defaults() -> None:
    assert _norm_single_param({"name": "limit"}, "query") == {
        "name": "limit",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
    }


def test_norm_single_param_dict_spec_type_folded_into_schema() -> None:
    assert _norm_single_param({"name": "limit", "type": "integer"}, "query") == {
        "name": "limit",
        "in": "query",
        "required": False,
        "schema": {"type": "integer"},
    }


def test_norm_single_param_dict_spec_malformed_passthrough() -> None:
    # Missing "name": defaults still apply, no crash.
    assert _norm_single_param({"type": "integer"}, "query") == {
        "in": "query",
        "required": False,
        "schema": {"type": "integer"},
    }
    # Explicit fields win over defaults; a leftover "type" next to an explicit
    # "schema" is preserved (pre-refactor behavior, pinned here).
    d = _norm_single_param(
        {
            "name": "x",
            "in": "path",
            "required": True,
            "type": "int",
            "schema": {"type": "string"},
        },
        "query",
    )
    assert d == {
        "name": "x",
        "in": "path",
        "required": True,
        "type": "int",
        "schema": {"type": "string"},
    }


def test_norm_query_params_mapping_types() -> None:
    res = _norm_query_params_mapping({"limit": int, "flag": bool, 7: float, "x": object}, "query")
    assert res == [
        {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}},
        {"name": "flag", "in": "query", "required": False, "schema": {"type": "boolean"}},
        {"name": "7", "in": "query", "required": False, "schema": {"type": "number"}},
        {"name": "x", "in": "query", "required": False, "schema": {"type": "string"}},
    ]
    hdr = _norm_query_params_mapping({"X-N": int}, "header")
    assert hdr[0]["in"] == "header"
    assert hdr[0]["schema"] == {"type": "integer"}


def test_norm_extra_openapi_params_combines_and_skips_malformed() -> None:
    res = _norm_extra_openapi_params(
        [{"name": "X-Custom", "in": "header", "required": True}],
        [123, "q", {"name": "limit", "type": "integer"}, None],
        {"X-Trace": int},
    )
    assert res == [
        {"name": "X-Custom", "in": "header", "required": True},
        {"name": "q", "in": "query", "required": False, "schema": {"type": "string"}},
        {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}},
        {"name": "X-Trace", "in": "header", "required": False, "schema": {"type": "integer"}},
    ]
    assert _norm_extra_openapi_params(None, None, None) is None
    assert _norm_extra_openapi_params([], [], []) is None


def test_body_param_extraction_narrowed_exception_handling() -> None:
    # The Rust side of add_route also calls inspect.signature(handler), so the
    # handler must survive Rust introspection; the exception is raised on
    # Python-side body-param extraction, when ``param.annotation`` is read.
    def _param_cls(exc: type[Exception]) -> type[inspect.Parameter]:
        class P(inspect.Parameter):
            @property
            def annotation(self) -> Any:
                raise exc("boom")

        return P

    class Handler:
        __name__ = "handler"

        def __call__(self, payload: str) -> str:
            return "ok"

    def _handler(exc_cls: type[Exception]) -> Handler:
        h = Handler()
        h.__signature__ = inspect.Signature(
            [_param_cls(exc_cls)("payload", inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        )
        return h

    app = App()
    # Errors inside the narrowed tuple are swallowed: registration succeeds with
    # the default body param name.
    for exc_cls in (AttributeError, TypeError, ValueError):
        h = _handler(exc_cls)
        registered = app.get(f"/ok/{exc_cls.__name__}")(h)
        assert registered is h
    # Anything outside (AttributeError, TypeError, ValueError) now surfaces.
    with pytest.raises(KeyError):
        app.get("/boom")(_handler(KeyError))
