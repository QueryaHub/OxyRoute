from __future__ import annotations

import inspect
import json
import logging
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any, TypeVar

from . import _oxyroute
from .docs_ui import docs_html, normalize_docs_ui
from .response import Response
from .router import APIRouter, join_path

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])
Dep = Callable[..., Any] | _oxyroute.PyDepends


def _unwrap_dep(f: Dep) -> Any:
    if isinstance(f, _oxyroute.PyDepends):
        return f.dependency()
    return f


class _ProtocolWrapper:
    __slots__ = ("__oxyroute_path_template__", "_inner", "status")

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.status: int = 500
        self.__oxyroute_path_template__: str = ""

    def __oxyroute_set_path_template__(self, template: str) -> None:
        self.__oxyroute_path_template__ = template

    def response_empty(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status = status
        self._inner.response_empty(status, headers)

    def response_str(self, status: int, headers: list[tuple[str, str]], body: str) -> None:
        self.status = status
        self._inner.response_str(status, headers, body)

    def response_bytes(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.status = status
        self._inner.response_bytes(status, headers, body)

    def response_file(self, status: int, headers: list[tuple[str, str]], file_path: str) -> None:
        self.status = status
        self._inner.response_file(status, headers, file_path)

    def response_file_range(
        self,
        status: int,
        headers: list[tuple[str, str]],
        file_path: str,
        offset: int,
        count: int,
    ) -> None:
        self.status = status
        self._inner.response_file_range(status, headers, file_path, offset, count)

    def response_stream(self, status: int, headers: list[tuple[str, str]]) -> Any:
        self.status = status
        return self._inner.response_stream(status, headers)

    def accept(self, *args: Any, **kwargs: Any) -> Any:
        self.status = 101
        return self._inner.accept(*args, **kwargs)

    def close(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.close(*args, **kwargs)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner(*args, **kwargs)

    def __aiter__(self) -> Any:
        return self._inner.__aiter__()

    def __anext__(self) -> Any:
        return self._inner.__anext__()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _norm_dependencies(
    deps: list[tuple[str, Dep]] | None,
) -> list[tuple[str, Any]] | None:
    if not deps:
        return None
    return [(n, _unwrap_dep(c)) for n, c in deps]


def _norm_type_to_schema(t: Any) -> dict[str, Any]:
    if t is int:
        return {"type": "integer"}
    if t is float:
        return {"type": "number"}
    if t is bool:
        return {"type": "boolean"}
    if t is str:
        return {"type": "string"}
    if isinstance(t, Mapping):
        return dict(t)
    return {"type": "string"}


def _norm_extra_openapi_params(
    parameters: list[Mapping[str, Any]] | None,
    query_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None,
    header_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None,
) -> list[dict[str, Any]] | None:
    res: list[dict[str, Any]] = []
    if parameters:
        for p in parameters:
            res.append(dict(p))
    if query_params:
        if isinstance(query_params, Mapping):
            for k, v in query_params.items():
                res.append(
                    {
                        "name": str(k),
                        "in": "query",
                        "required": False,
                        "schema": _norm_type_to_schema(v),
                    }
                )
        elif isinstance(query_params, list):
            for item in query_params:
                if isinstance(item, str):
                    res.append(
                        {
                            "name": item,
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        }
                    )
                elif isinstance(item, Mapping):
                    d = dict(item)
                    d.setdefault("in", "query")
                    d.setdefault("required", False)
                    if "schema" not in d and "type" in d:
                        d["schema"] = {"type": d.pop("type")}
                    elif "schema" not in d:
                        d["schema"] = {"type": "string"}
                    res.append(d)
    if header_params:
        if isinstance(header_params, Mapping):
            for k, v in header_params.items():
                res.append(
                    {
                        "name": str(k),
                        "in": "header",
                        "required": False,
                        "schema": _norm_type_to_schema(v),
                    }
                )
        elif isinstance(header_params, list):
            for item in header_params:
                if isinstance(item, str):
                    res.append(
                        {
                            "name": item,
                            "in": "header",
                            "required": False,
                            "schema": {"type": "string"},
                        }
                    )
                elif isinstance(item, Mapping):
                    d = dict(item)
                    d.setdefault("in", "header")
                    d.setdefault("required", False)
                    if "schema" not in d and "type" in d:
                        d["schema"] = {"type": d.pop("type")}
                    elif "schema" not in d:
                        d["schema"] = {"type": "string"}
                    res.append(d)
    return res if res else None


def Depends(call: Callable[..., Any]) -> _oxyroute.PyDepends:
    """Marker for a dependency factory; used with ``dependencies=[("name", Depends(fn)), ...]``."""
    return _oxyroute.PyDepends(call)


def _make_lifespan_cm(lifespan: Any, app: App) -> Any:
    """
    Instantiate the ``lifespan`` async context manager for ``app``.

    FastAPI style: call the factory with the app instance (``async def lifespan(app):``).
    A zero-positional-argument factory (``async def lifespan():``) is also supported;
    the arity is detected via ``inspect.signature``. A non-callable that already is an
    async context manager is passed through unchanged.
    """
    if not callable(lifespan):
        return lifespan
    positional = 1
    try:
        sig = inspect.signature(lifespan)
        positional = sum(
            1
            for p in sig.parameters.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
    except (TypeError, ValueError):
        pass
    return lifespan(app) if positional >= 1 else lifespan()


class App:
    """
    Application object: pass a module instance to Granian, e.g.
    ``granian app:app --interface rsgi``. RSGI is the only supported transport;
    the legacy ASGI bridge was removed in v0.3.0.

    ``state`` is an empty ``types.SimpleNamespace`` for per-process data; set fields in
    ``on_startup`` / ``__rsgi_init__`` / a ``lifespan`` context manager or a factory, or on
    a subclass. In-memory data is not shared across Granian worker processes.

    ``lifespan`` is an optional async-context-manager factory (FastAPI style)::

        @asynccontextmanager
        async def lifespan(app: App):
            app.state.pool = await create_pool()
            yield
            await app.state.pool.close()


        app = App(lifespan=lifespan)

    The factory is called with the app instance; a zero-argument factory
    (``async def lifespan():``) is also accepted. It is entered in ``__rsgi_init__``
    **after** :meth:`on_startup` and exited in ``__rsgi_del__`` **before**
    :meth:`on_shutdown` (LIFO). A raising ``__aenter__`` propagates at startup
    (fail fast); a raising ``__aexit__`` is logged, not re-raised.
    """

    def __init__(
        self,
        title: str = "OxyRoute",
        *,
        include_openapi: bool = True,
        openapi_version: str = "3.1.0",
        docs_ui: str | None = None,
        openapi_description: str | None = None,
        openapi_contact: Mapping[str, Any] | None = None,
        openapi_servers: list[Mapping[str, Any]] | None = None,
        access_log_hook: Callable[[Any, int, float, str], None] | None = None,
        max_concurrency: int | None = None,
        lifespan: Callable[..., Any] | None = None,
    ) -> None:
        self._app = _oxyroute.App(include_openapi=include_openapi)
        self._app.set_openapi_title(title)
        if openapi_version != "3.1.0":
            self._app.set_openapi_version(openapi_version)
        if max_concurrency is not None:
            self._app.set_max_concurrency(max_concurrency)
        self.title = title
        self.access_log_hook = access_log_hook
        # Per-process mutable bag for ``on_startup`` / lifespan / factory setup (DB pool, …).
        self.state: SimpleNamespace = SimpleNamespace()
        # Async-context-manager factory entered in ``__rsgi_init__`` / exited in ``__rsgi_del__``.
        self._lifespan_factory = lifespan
        self._lifespan_cm: Any = None
        self._lifespan_entered: bool = False
        self._docs_ui: str | None = normalize_docs_ui(docs_ui)
        self._docs_mounted: bool = False
        # Tracks request-middleware count so `set_middleware` can warn before it silently
        # clobbers anything registered via `add_middleware` (issue #209).
        self._request_mw_count: int = 0
        if (
            openapi_description is not None
            or openapi_contact is not None
            or openapi_servers is not None
        ):
            self.set_openapi_info(
                description=openapi_description,
                contact=openapi_contact,
                servers=openapi_servers,
            )
        if self._docs_ui is not None:
            self.mount_docs("/docs", ui=self._docs_ui)

    def set_max_concurrency(self, limit: int) -> None:
        """Set maximum in-flight requests limit (0 to disable / unlimited)."""
        self._app.set_max_concurrency(limit or 0)

    def get_max_concurrency(self) -> int:
        """Get the configured maximum concurrency limit (0 if unlimited)."""
        return self._app.get_max_concurrency()

    def get_in_flight(self) -> int:
        """Get the current number of in-flight requests."""
        return self._app.get_in_flight()

    def shutdown_websockets(self, code: int = 1001) -> None:
        """Notify and close all active WebSocket connections with a close status code (default: 1001 Going Away)."""
        self._app.shutdown_websockets(code)

    def freeze(self) -> None:
        """After ``freeze()``, no more route registration (matches Rust app state)."""
        self._app.freeze()

    def set_openapi_served(self, enabled: bool) -> None:
        """Enable or disable the built-in ``GET /openapi.json`` route."""
        self._app.set_openapi_served(enabled)

    def set_openapi_version(self, version: str) -> None:
        """Set the OpenAPI specification version (default: '3.1.0')."""
        self._app.set_openapi_version(version)

    def set_openapi_info(
        self,
        *,
        description: str | None = None,
        contact: Mapping[str, Any] | None = None,
        servers: list[Mapping[str, Any]] | None = None,
    ) -> None:
        """
        Enrich the OpenAPI document ``info`` and optional ``servers`` list.

        ``contact`` is an OpenAPI contact object (e.g. ``{"name": "…", "email": "…"}``).
        ``servers`` is a list of ``{"url": "…", "description": "…"}`` objects.
        """
        contact_json = json.dumps(dict(contact)) if contact is not None else None
        servers_json = json.dumps([dict(s) for s in servers]) if servers is not None else None
        self._app.set_openapi_info(description, contact_json, servers_json)

    def mount_docs(
        self,
        path: str = "/docs",
        *,
        ui: str = "scalar",
        openapi_url: str = "/openapi.json",
        scalar_js_url: str | None = None,
        scalar_js_sri: str | None = None,
        swagger_css_url: str | None = None,
        swagger_css_sri: str | None = None,
        swagger_js_url: str | None = None,
        swagger_js_sri: str | None = None,
    ) -> None:
        """
        Register ``GET path`` serving Scalar or Swagger UI against ``openapi_url``.

        UI assets load from a public CDN with pinned versions and Subresource Integrity (SRI);
        set CSP ``script-src`` / ``style-src`` accordingly (or disable security-header presets
        that block CDN scripts on the docs route). Custom or self-hosted asset URLs and SRIs
        can be specified via ``scalar_js_url``, ``swagger_css_url``, ``swagger_js_url``, etc.
        """
        ui_n = normalize_docs_ui(ui)
        if ui_n is None:
            raise ValueError("ui is required")
        path = path.rstrip("/") or "/docs"

        docs_kwargs: dict[str, str | None] = {
            "ui": ui_n,
            "title": self.title,
            "openapi_url": openapi_url,
        }
        if scalar_js_url is not None:
            docs_kwargs["scalar_js_url"] = scalar_js_url
        if scalar_js_sri is not None:
            docs_kwargs["scalar_js_sri"] = scalar_js_sri
        if swagger_css_url is not None:
            docs_kwargs["swagger_css_url"] = swagger_css_url
        if swagger_css_sri is not None:
            docs_kwargs["swagger_css_sri"] = swagger_css_sri
        if swagger_js_url is not None:
            docs_kwargs["swagger_js_url"] = swagger_js_url
        if swagger_js_sri is not None:
            docs_kwargs["swagger_js_sri"] = swagger_js_sri

        html = docs_html(**docs_kwargs)  # type: ignore[arg-type]
        headers = {"content-type": "text/html; charset=utf-8"}

        def _docs() -> Response:
            return Response(body=html, status=200, headers=headers)

        self.get(path)(_docs)
        self._docs_ui = ui_n
        self._docs_mounted = True

    async def setup_database(
        self,
        url: str,
        max_connections: int = 10,
        *,
        min_connections: int = 1,
        acquire_timeout_secs: float = 3.0,
        idle_timeout_secs: float = 600.0,
        max_lifetime_secs: float = 1800.0,
    ) -> None:
        """
        Connect to a PostgreSQL database and store the pool in the Rust hot path.
        Must be awaited (e.g. inside ``on_startup``).

        Pool tuning (all durations are seconds and must be finite and >= 0):
        ``min_connections`` and ``max_connections`` bound the pool size,
        ``acquire_timeout_secs`` is how long to wait for a free connection,
        ``idle_timeout_secs`` closes connections left idle that long, and
        ``max_lifetime_secs`` recycles connections after that long.
        """
        await self._app.setup_database(
            url,
            max_connections,
            min_connections=min_connections,
            acquire_timeout_secs=acquire_timeout_secs,
            idle_timeout_secs=idle_timeout_secs,
            max_lifetime_secs=max_lifetime_secs,
        )

    async def close_database(self) -> None:
        """
        Close the global PostgreSQL connection pool.
        Must be awaited (e.g. inside ``on_shutdown``).
        """
        await self._app.close_database()

    def include_router(
        self,
        router: APIRouter,
        prefix: str = "",
        **defaults: Any,
    ) -> None:
        """
        Mount routes from an :class:`APIRouter` on this app with an optional path prefix.
        Per-route options win over ``**defaults`` (same keys as the ``get`` / ``post`` / … decorators).
        """
        regmap: dict[str, Callable[..., Any]] = {
            "GET": App.get,
            "POST": App.post,
            "PUT": App.put,
            "PATCH": App.patch,
            "DELETE": App.delete,
            "OPTIONS": App.options,
        }
        for method, rel, handler, opts in router._routes:
            merged: dict[str, Any] = {**defaults, **opts}
            full = join_path(prefix, rel)
            reg = regmap[method]
            allowed = {p for p in inspect.signature(reg).parameters if p not in ("self", "path")}
            kw: dict[str, Any] = {k: v for k, v in merged.items() if k in allowed}
            reg(self, full, **kw)(handler)

    def add_exception_handler(
        self, exc_type: type[BaseException], handler: Callable[..., Any]
    ) -> None:
        """
        Register a global exception handler for a specific exception type.
        """
        self._app.add_exception_handler(exc_type, handler)

    def exception_handler(self, exc_type: type[BaseException]) -> Callable[[F], F]:
        """
        Decorator to register a global exception handler for a specific exception type.

        Example::

            @app.exception_handler(ValueError)
            def handle_value_error(scope, exc: ValueError):
                return Response(status=400, body=str(exc).encode())
        """

        def decorator(handler: F) -> F:
            self.add_exception_handler(exc_type, handler)
            return handler

        return decorator

    def set_middleware(self, handler: Callable[..., Any] | None) -> None:
        """
        One optional pre-route callback ``(scope, protocol)`` — return ``None`` to pass through.

        For any other return value, the same rules apply as for route handlers
        (e.g. :class:`oxyroute.Response` or a ``dict`` with ``status`` / ``body`` / ``headers``);
        the response is sent and routing / body read is skipped. Runs **before** the request
        body is read (e.g. for CORS preflight).

        **Replaces** the entire request-middleware stack, including anything registered via
        :meth:`add_middleware` (or :func:`oxyroute.cors.apply_cors` / :func:`oxyroute.csrf.apply_csrf`,
        which use :meth:`add_middleware` internally). Prefer :meth:`add_middleware` to compose
        multiple middlewares instead of replacing what is already registered (issue #209).
        """
        if handler is not None and self._request_mw_count > 0:
            warnings.warn(
                f"set_middleware() is replacing {self._request_mw_count} already-registered "
                "request middleware(s) (e.g. from add_middleware/apply_cors/apply_csrf). "
                "Use add_middleware() instead to compose middlewares without clobbering them.",
                stacklevel=2,
            )
        self._app.set_middleware(handler)
        self._request_mw_count = 1 if handler is not None else 0

    def add_middleware(self, handler: Callable[..., Any], phase: str = "request") -> None:
        """
        Append ``handler`` to the middleware stack instead of replacing it.

        ``phase`` is one of ``"request"`` (runs before routing, same contract as
        :meth:`set_middleware`), ``"response"`` (runs on the outgoing response, before
        CORS / security-header merging), or ``"both"``. Request middlewares run in
        registration order; the first one to return a non-``None`` value short-circuits
        the rest and is sent as the response.
        """
        if phase in ("request", "both"):
            self._request_mw_count += 1
        self._app.add_middleware(handler, phase)

    def set_cors(self, config: Any | None) -> None:
        """
        Optional CORS object (e.g. :class:`oxyroute.cors.CORSConfig`) for merging response
        headers. Used together with :func:`oxyroute.cors.apply_cors` or a custom
        :meth:`set_middleware` for preflight. Pass ``None`` to disable.
        """
        self._app.set_cors(config)

    def set_security_headers(self, config: Any | None) -> None:
        """
        Optional preset (e.g. :class:`oxyroute.security_headers.SecurityHeadersConfig`) — merged
        into responses when a header of the same name is not already set. Pass ``None`` to disable.
        """
        self._app.set_security_headers(config)

    def mount(self, path: str, app: Any) -> None:
        """Mount another application or handler at a specific path prefix."""
        path = path.rstrip("/")
        # Mount the exact prefix
        self.get(path)(app)
        self.get(path + "/")(app)
        # Mount all subpaths
        self.get(path + "/*path")(app)

    def get(
        self,
        path: str,
        *,
        require_jwt: bool = False,
        jwt_secret: str | None = None,
        algorithms: list[str] | None = None,
        jwt_issuer: str | None = None,
        jwt_audience: str | None = None,
        jwt_leeway: int | None = None,
        jwt_cookie: str | None = None,
        dependencies: list[tuple[str, Dep]] | None = None,
        tags: list[str] | None = None,
        parameters: list[Mapping[str, Any]] | None = None,
        query_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        header_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        rate_limit: str | None = None,
        rate_limit_key: str | None = None,
    ) -> Callable[[F], F]:
        return self._route(
            "GET",
            path,
            require_jwt,
            jwt_secret,
            algorithms,
            read_json_body=False,
            dependencies=dependencies,
            read_form_body=False,
            jwt_issuer=jwt_issuer,
            jwt_audience=jwt_audience,
            jwt_leeway=jwt_leeway,
            jwt_cookie=jwt_cookie,
            tags=tags,
            parameters=parameters,
            query_params=query_params,
            header_params=header_params,
            rate_limit=rate_limit,
            rate_limit_key=rate_limit_key,
        )

    def post(
        self,
        path: str,
        *,
        require_jwt: bool = False,
        jwt_secret: str | None = None,
        algorithms: list[str] | None = None,
        read_json_body: bool = True,
        read_form_body: bool = False,
        jwt_issuer: str | None = None,
        jwt_audience: str | None = None,
        jwt_leeway: int | None = None,
        jwt_cookie: str | None = None,
        body_model: Any | None = None,
        body_schema: Mapping[str, Any] | None = None,
        dependencies: list[tuple[str, Dep]] | None = None,
        tags: list[str] | None = None,
        parameters: list[Mapping[str, Any]] | None = None,
        query_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        header_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        rate_limit: str | None = None,
        rate_limit_key: str | None = None,
    ) -> Callable[[F], F]:
        return self._route(
            "POST",
            path,
            require_jwt,
            jwt_secret,
            algorithms,
            read_json_body,
            dependencies=dependencies,
            read_form_body=read_form_body,
            jwt_issuer=jwt_issuer,
            jwt_audience=jwt_audience,
            jwt_leeway=jwt_leeway,
            jwt_cookie=jwt_cookie,
            body_model=body_model,
            body_schema=body_schema,
            tags=tags,
            parameters=parameters,
            query_params=query_params,
            header_params=header_params,
            rate_limit=rate_limit,
            rate_limit_key=rate_limit_key,
        )

    def put(
        self,
        path: str,
        *,
        require_jwt: bool = False,
        jwt_secret: str | None = None,
        algorithms: list[str] | None = None,
        read_json_body: bool = True,
        read_form_body: bool = False,
        jwt_issuer: str | None = None,
        jwt_audience: str | None = None,
        jwt_leeway: int | None = None,
        jwt_cookie: str | None = None,
        body_model: Any | None = None,
        body_schema: Mapping[str, Any] | None = None,
        dependencies: list[tuple[str, Dep]] | None = None,
        tags: list[str] | None = None,
        parameters: list[Mapping[str, Any]] | None = None,
        query_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        header_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        rate_limit: str | None = None,
        rate_limit_key: str | None = None,
    ) -> Callable[[F], F]:
        return self._route(
            "PUT",
            path,
            require_jwt,
            jwt_secret,
            algorithms,
            read_json_body,
            dependencies=dependencies,
            read_form_body=read_form_body,
            jwt_issuer=jwt_issuer,
            jwt_audience=jwt_audience,
            jwt_leeway=jwt_leeway,
            jwt_cookie=jwt_cookie,
            body_model=body_model,
            body_schema=body_schema,
            tags=tags,
            parameters=parameters,
            query_params=query_params,
            header_params=header_params,
            rate_limit=rate_limit,
            rate_limit_key=rate_limit_key,
        )

    def patch(
        self,
        path: str,
        *,
        require_jwt: bool = False,
        jwt_secret: str | None = None,
        algorithms: list[str] | None = None,
        read_json_body: bool = True,
        read_form_body: bool = False,
        jwt_issuer: str | None = None,
        jwt_audience: str | None = None,
        jwt_leeway: int | None = None,
        jwt_cookie: str | None = None,
        body_model: Any | None = None,
        body_schema: Mapping[str, Any] | None = None,
        dependencies: list[tuple[str, Dep]] | None = None,
        tags: list[str] | None = None,
        parameters: list[Mapping[str, Any]] | None = None,
        query_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        header_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        rate_limit: str | None = None,
        rate_limit_key: str | None = None,
    ) -> Callable[[F], F]:
        return self._route(
            "PATCH",
            path,
            require_jwt,
            jwt_secret,
            algorithms,
            read_json_body,
            dependencies=dependencies,
            read_form_body=read_form_body,
            jwt_issuer=jwt_issuer,
            jwt_audience=jwt_audience,
            jwt_leeway=jwt_leeway,
            jwt_cookie=jwt_cookie,
            body_model=body_model,
            body_schema=body_schema,
            tags=tags,
            parameters=parameters,
            query_params=query_params,
            header_params=header_params,
            rate_limit=rate_limit,
            rate_limit_key=rate_limit_key,
        )

    def delete(
        self,
        path: str,
        *,
        require_jwt: bool = False,
        jwt_secret: str | None = None,
        algorithms: list[str] | None = None,
        jwt_issuer: str | None = None,
        jwt_audience: str | None = None,
        jwt_leeway: int | None = None,
        jwt_cookie: str | None = None,
        dependencies: list[tuple[str, Dep]] | None = None,
        tags: list[str] | None = None,
        parameters: list[Mapping[str, Any]] | None = None,
        query_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        header_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        rate_limit: str | None = None,
        rate_limit_key: str | None = None,
    ) -> Callable[[F], F]:
        return self._route(
            "DELETE",
            path,
            require_jwt,
            jwt_secret,
            algorithms,
            read_json_body=False,
            dependencies=dependencies,
            read_form_body=False,
            jwt_issuer=jwt_issuer,
            jwt_audience=jwt_audience,
            jwt_leeway=jwt_leeway,
            jwt_cookie=jwt_cookie,
            tags=tags,
            parameters=parameters,
            query_params=query_params,
            header_params=header_params,
            rate_limit=rate_limit,
            rate_limit_key=rate_limit_key,
        )

    def websocket(
        self,
        path: str,
        *,
        allowed_origins: Sequence[str] | None = None,
    ) -> Callable[[F], F]:
        """
        Register a native RSGI WebSocket handler.

        ``path`` uses the same ``matchit`` syntax as HTTP routes (e.g. ``/ws/:room``).
        The handler receives a single :class:`oxyroute.WebSocket` argument; ``await``
        :meth:`oxyroute.WebSocket.accept` once before sending or receiving frames.

        Parameters:
        - ``allowed_origins``: Optional list or tuple of trusted Origin header values
          (e.g. ``["https://app.example.com"]`` or ``["*"]``) to protect against
          Cross-Site WebSocket Hijacking (CSWSH). If specified and the handshake's
          ``Origin`` header is missing or disallowed, the connection is closed immediately
          with code 1008 (Policy Violation) before the handler runs or handshake completes.

        Sync handlers run inline (the Rust dispatcher does not bridge them through Tokio
        twice); async handlers are awaited on Granian's loop.
        """
        origins_list = list(allowed_origins) if allowed_origins is not None else None

        def wrap(handler: F) -> F:
            self._app.add_websocket_route(path, handler, allowed_origins=origins_list)
            return handler

        return wrap

    def options(
        self,
        path: str,
        *,
        require_jwt: bool = False,
        jwt_secret: str | None = None,
        algorithms: list[str] | None = None,
        jwt_issuer: str | None = None,
        jwt_audience: str | None = None,
        jwt_leeway: int | None = None,
        jwt_cookie: str | None = None,
        dependencies: list[tuple[str, Dep]] | None = None,
        tags: list[str] | None = None,
        parameters: list[Mapping[str, Any]] | None = None,
        query_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        header_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        rate_limit: str | None = None,
        rate_limit_key: str | None = None,
    ) -> Callable[[F], F]:
        return self._route(
            "OPTIONS",
            path,
            require_jwt,
            jwt_secret,
            algorithms,
            read_json_body=False,
            dependencies=dependencies,
            read_form_body=False,
            jwt_issuer=jwt_issuer,
            jwt_audience=jwt_audience,
            jwt_leeway=jwt_leeway,
            jwt_cookie=jwt_cookie,
            tags=tags,
            parameters=parameters,
            query_params=query_params,
            header_params=header_params,
            rate_limit=rate_limit,
            rate_limit_key=rate_limit_key,
        )

    def _route(
        self,
        method: str,
        path: str,
        require_jwt: bool,
        jwt_secret: str | None,
        algorithms: list[str] | None,
        read_json_body: bool,
        dependencies: list[tuple[str, Dep]] | None,
        *,
        read_form_body: bool = False,
        jwt_issuer: str | None = None,
        jwt_audience: str | None = None,
        jwt_leeway: int | None = None,
        jwt_cookie: str | None = None,
        body_model: Any | None = None,
        body_schema: Mapping[str, Any] | None = None,
        tags: list[str] | None = None,
        parameters: list[Mapping[str, Any]] | None = None,
        query_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        header_params: list[str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        rate_limit: str | None = None,
        rate_limit_key: str | None = None,
    ) -> Callable[[F], F]:
        dlist = _norm_dependencies(dependencies)
        extra_params = _norm_extra_openapi_params(parameters, query_params, header_params)
        extra_params_json = json.dumps(extra_params) if extra_params else None

        def wrap(handler: F) -> F:
            nonlocal body_model
            if body_model is not None and body_schema is not None:
                raise TypeError("use only one of body_model and body_schema")

            target_body_model = body_model
            body_param_name = "json"

            if callable(handler):
                try:
                    sig = inspect.signature(handler)
                    reserved_names = {
                        "request",
                        "claims",
                        "query",
                        "form",
                        "files",
                        "protocol",
                        "scope",
                    }
                    if dlist:
                        for dep_tuple in dlist:
                            if isinstance(dep_tuple, tuple) and len(dep_tuple) >= 1:
                                reserved_names.add(dep_tuple[0])

                    if target_body_model is None and body_schema is None:
                        for p_name, param in sig.parameters.items():
                            if p_name in reserved_names:
                                continue
                            ann = param.annotation
                            if (
                                ann is not inspect.Parameter.empty
                                and isinstance(ann, type)
                                and hasattr(ann, "model_validate")
                                and hasattr(ann, "model_json_schema")
                            ):
                                target_body_model = ann
                                body_param_name = p_name
                                break
                    elif target_body_model is not None:
                        for p_name, param in sig.parameters.items():
                            if p_name in reserved_names:
                                continue
                            if param.annotation is target_body_model or p_name == "json":
                                body_param_name = p_name
                                break
                        else:
                            for p_name in sig.parameters:
                                if p_name not in reserved_names and not p_name.startswith("*"):
                                    body_param_name = p_name
                                    break
                except Exception:
                    pass

            rj = read_json_body
            if read_form_body:
                rj = False
            body_schema_json: str | None = None
            if target_body_model is not None:
                body_schema_json = json.dumps(target_body_model.model_json_schema())
            elif body_schema is not None:
                body_schema_json = json.dumps(body_schema)
            self._app.add_route(
                method,
                path,
                handler,
                require_jwt,
                jwt_secret,
                algorithms,
                rj,
                read_form_body,
                dlist,
                jwt_issuer,
                jwt_audience,
                jwt_leeway,
                jwt_cookie,
                body_schema_json,
                target_body_model,
                tags,
                body_param_name,
                extra_params_json,
                rate_limit,
                rate_limit_key,
            )
            return handler

        return wrap

    @staticmethod
    def _run_lifespan(coro: Any, loop: Any | None) -> Any:
        """
        Granian calls sync ``__rsgi_init__(loop)`` / ``__rsgi_del__(loop)`` with a
        **non-running** event loop — use ``run_until_complete``. TestClient and
        ``await app.__rsgi_init__()`` pass no loop and receive the coroutine.
        """
        if loop is not None and hasattr(loop, "run_until_complete"):
            try:
                running = bool(loop.is_running())
            except Exception:
                running = False
            if not running:
                return loop.run_until_complete(coro)
        return coro

    async def on_startup(self) -> None:
        """
        Per-worker async startup. Override in a subclass; the base class runs this from
        sync :meth:`__rsgi_init__` under Granian.
        """
        return None

    async def on_shutdown(self) -> None:
        """Per-worker async teardown. Closes active WebSockets with 1001 Going Away and closes DB pool."""
        self.shutdown_websockets(1001)
        await self.close_database()

    async def _lifespan_startup(self) -> None:
        """
        Run ``on_startup``, then enter the optional ``lifespan`` context manager.

        An exception from ``__aenter__`` propagates — worker startup fails fast.
        """
        await self.on_startup()
        factory = self._lifespan_factory
        if factory is None:
            return
        cm = _make_lifespan_cm(factory, self)
        self._lifespan_cm = cm
        await cm.__aenter__()
        self._lifespan_entered = True

    async def _lifespan_shutdown(self) -> None:
        """
        Exit the ``lifespan`` context manager (if it was entered), then run ``on_shutdown``
        — the reverse (LIFO) order of startup. An exception from ``__aexit__`` is logged,
        not re-raised: teardown still runs ``on_shutdown``.
        """
        cm = self._lifespan_cm
        if cm is not None and self._lifespan_entered:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                logger.exception("lifespan context manager __aexit__ failed")
        await self.on_shutdown()

    def __rsgi_init__(self, loop: Any | None = None, *args: Any, **kwargs: Any) -> Any:
        """
        RSGI worker startup (Granian-compatible).

        Granian invokes this as a **sync** method with the worker ``loop`` (not running)
        and expects ``loop.run_until_complete(...)``. Prefer overriding :meth:`on_startup`
        or passing a ``lifespan`` context manager instead of this method. When called
        with no ``loop`` (tests), returns the startup coroutine (``on_startup`` + lifespan
        enter) for the caller to await.
        """
        return self._run_lifespan(self._lifespan_startup(), loop)

    def __rsgi_del__(self, loop: Any | None = None, *args: Any, **kwargs: Any) -> Any:
        """RSGI worker teardown; see :meth:`__rsgi_init__` / :meth:`on_shutdown` / ``lifespan``."""
        return self._run_lifespan(self._lifespan_shutdown(), loop)

    async def __rsgi__(self, scope: Any, protocol: Any) -> Any:
        """
        Granian awaits this coroutine. Native ``handle_rsgi`` may return ``None`` immediately
        (sync short-circuit for openapi / 404 / 405) or an awaitable (full async path).
        """
        if self.access_log_hook:
            start = time.perf_counter_ns()
            p = _ProtocolWrapper(protocol)
            try:
                r = self._app.handle_rsgi(scope, p)
                if r is not None and inspect.isawaitable(r):
                    await r
                return r
            finally:
                dur = (time.perf_counter_ns() - start) / 1000000.0
                self.access_log_hook(scope, p.status, dur, p.__oxyroute_path_template__)

        r = self._app.handle_rsgi(scope, protocol)
        if r is None or not inspect.isawaitable(r):
            return r
        return await r

    def handle_rsgi(self, scope: Any, protocol: Any) -> Any:
        """Forward to the native ``handle_rsgi`` coroutine."""
        return self._app.handle_rsgi(scope, protocol)

    def openapi_json(self) -> str:
        return self._app.openapi_json()
