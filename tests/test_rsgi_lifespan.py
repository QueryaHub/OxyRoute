"""RSGI lifespan hooks: ``on_startup`` / ``lifespan`` context manager (issues #18 / #130 / #278)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from oxyroute import App
from oxyroute.testing import TestClient


def test_app_state_is_simple_namespace() -> None:
    a = App()
    assert isinstance(a.state, SimpleNamespace)
    a.state.pool = "mock"
    assert a.state.pool == "mock"


def test_base_rsgi_init_and_del_are_noop() -> None:
    async def _go() -> None:
        a = App()
        # No-arg: returns coroutine (TestClient / await style).
        await a.__rsgi_init__()
        await a.__rsgi_del__()

    asyncio.run(_go())


def test_on_startup_sets_state() -> None:
    class WorkerApp(App):
        async def on_startup(self) -> None:
            self.marker = 7

    async def _go() -> None:
        a = WorkerApp()
        assert not hasattr(a, "marker")
        await a.__rsgi_init__()
        assert a.marker == 7

    asyncio.run(_go())


def test_granian_style_sync_init_with_non_running_loop() -> None:
    class WorkerApp(App):
        async def on_startup(self) -> None:
            self.state.ready = True

    a = WorkerApp()
    loop = asyncio.new_event_loop()
    try:
        # Granian: sync call with a non-running loop.
        result = a.__rsgi_init__(loop)
        assert result is None
        assert a.state.ready is True
        a.__rsgi_del__(loop)
    finally:
        loop.close()


def test_subclass_legacy_async_rsgi_init_still_awaitable() -> None:
    class WorkerApp(App):
        async def __rsgi_init__(self, *args, **kwargs) -> None:
            self.marker = 7
            return None

    async def _go() -> None:
        a = WorkerApp()
        await a.__rsgi_init__()
        assert a.marker == 7

    asyncio.run(_go())


# --- issue #278: ``App(lifespan=...)`` async-context-manager support ---


def test_lifespan_cm_startup_state_and_shutdown_cleanup() -> None:
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(app: App):
        app.state.pool = "mock"
        events.append("enter")
        yield
        events.append("exit")
        app.state.pool = None

    app = App(lifespan=lifespan)

    async def _go() -> None:
        await app.__rsgi_init__()
        assert events == ["enter"]
        assert app.state.pool == "mock"
        await app.__rsgi_del__()
        assert events == ["enter", "exit"]
        assert app.state.pool is None

    asyncio.run(_go())


def test_lifespan_state_visible_to_handlers() -> None:
    @asynccontextmanager
    async def lifespan(app: App):
        app.state.ready = True
        yield
        app.state.ready = False

    app = App(lifespan=lifespan)

    @app.get("/ready")
    def ready() -> dict:
        return {"ready": getattr(app.state, "ready", False)}

    with TestClient(app) as client:
        assert client.get("/ready").json() == {"ready": True}
    assert app.state.ready is False


def test_lifespan_zero_arg_factory_supported() -> None:
    events: list[str] = []

    @asynccontextmanager
    async def lifespan():
        events.append("enter")
        yield
        events.append("exit")

    app = App(lifespan=lifespan)

    async def _go() -> None:
        await app.__rsgi_init__()
        await app.__rsgi_del__()

    asyncio.run(_go())
    assert events == ["enter", "exit"]


def test_lifespan_and_hook_ordering_is_lifo() -> None:
    events: list[str] = []

    class WorkerApp(App):
        async def on_startup(self) -> None:
            events.append("on_startup")

        async def on_shutdown(self) -> None:
            events.append("on_shutdown")

    @asynccontextmanager
    async def lifespan(app: App):
        events.append("lifespan_enter")
        yield
        events.append("lifespan_exit")

    app = WorkerApp(lifespan=lifespan)

    async def _go() -> None:
        await app.__rsgi_init__()
        assert events == ["on_startup", "lifespan_enter"]
        await app.__rsgi_del__()

    asyncio.run(_go())
    assert events == ["on_startup", "lifespan_enter", "lifespan_exit", "on_shutdown"]


def test_granian_style_sync_init_runs_lifespan_cm() -> None:
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(app: App):
        events.append("enter")
        yield
        events.append("exit")

    app = App(lifespan=lifespan)
    loop = asyncio.new_event_loop()
    try:
        # Granian: sync call with a non-running loop.
        assert app.__rsgi_init__(loop) is None
        assert events == ["enter"]
        app.__rsgi_del__(loop)
        assert events == ["enter", "exit"]
    finally:
        loop.close()


def test_no_lifespan_app_unchanged() -> None:
    app = App()
    assert app._lifespan_factory is None
    assert app._lifespan_cm is None

    async def _go() -> None:
        await app.__rsgi_init__()
        await app.__rsgi_del__()

    asyncio.run(_go())
    assert app._lifespan_cm is None


def test_lifespan_enter_error_fails_startup() -> None:
    @asynccontextmanager
    async def lifespan(app: App):
        raise RuntimeError("boom")
        yield

    app = App(lifespan=lifespan)
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(app.__rsgi_init__())
    # Startup failed before entering: teardown must not call ``__aexit__``.
    assert app._lifespan_entered is False


def test_lifespan_exit_error_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    @asynccontextmanager
    async def lifespan(app: App):
        yield
        raise RuntimeError("cleanup boom")

    app = App(lifespan=lifespan)

    async def _go() -> None:
        await app.__rsgi_init__()
        await app.__rsgi_del__()

    with caplog.at_level(logging.ERROR, logger="oxyroute.app"):
        asyncio.run(_go())
    assert "cleanup boom" in caplog.text
