"""SSE helper over RSGI protocol (issue #51) + mid-stream disconnect chaos tests (issue #283)."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from oxyroute import App, send_sse
from oxyroute.testing import (
    ChaosProtocol,
    asgi_test_app,
    cancel_and_join,
    chaos_scope,
    drive_rsgi,
    granian_disconnect_e2e,
    run_chaos,
    wait_until,
)


def test_sse_response_body_and_content_type() -> None:
    app = App()

    @app.get("/events")
    async def events(protocol: object) -> object:
        data = ["ready", "tick"]
        return await send_sse(protocol, data)  # type: ignore[arg-type]

    async def _run() -> None:
        transport = httpx.ASGITransport(app=asgi_test_app(app))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/events")
        assert r.status_code == 200
        assert "text/event-stream" in r.headers.get("content-type", "")
        assert "data: ready\n\n" in r.text
        assert "data: tick\n\n" in r.text

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Chaos: abrupt client disconnect mid-stream (issue #283)
# ---------------------------------------------------------------------------

_N_SSE_EVENTS = 8
_SSE_TEST_TIMEOUT = 5.0


def _sse_chaos_app(cleanup: list[str]) -> App:
    """App whose ``/events`` route streams ``_N_SSE_EVENTS`` SSE events.

    The generator appends to ``cleanup`` in its ``finally`` so tests can assert
    the cleanup block ran after the disconnect. ``/ping`` is a plain route used
    to verify the app keeps serving subsequent requests afterwards.
    """
    app = App()

    @app.get("/events")
    async def events(protocol: object) -> object:
        async def gen() -> object:
            try:
                for i in range(_N_SSE_EVENTS):
                    yield f"event-{i}"
            finally:
                cleanup.append("finally")

        return await send_sse(protocol, gen())  # type: ignore[arg-type]

    @app.get("/ping")
    async def ping() -> str:
        return "pong"

    return app


@pytest.mark.parametrize("disconnect_at", (0, 2, 5))
def test_sse_broken_pipe_mid_stream(disconnect_at: int) -> None:
    """The client's connection dies mid-write (broken pipe on ``send``).

    Asserts: no hang, exactly ``disconnect_at`` event chunks reached the stream,
    the generator's ``finally`` cleanup ran, the dispatch absorbed the handler
    error into its 500 fallback, and the app still serves later requests.
    """
    cleanup: list[str] = []
    app = _sse_chaos_app(cleanup)
    proto = ChaosProtocol(disconnect_after=disconnect_at, mode="pipe")

    async def _run() -> None:
        await drive_rsgi(app, chaos_scope("/events"), proto, timeout=_SSE_TEST_TIMEOUT)
        assert await wait_until(lambda: cleanup), "generator finally never ran"
        assert len(proto.stream.sent) == disconnect_at
        assert [status for status, _ in proto.late] == [500]
        ping = ChaosProtocol()
        await drive_rsgi(app, chaos_scope("/ping"), ping, timeout=_SSE_TEST_TIMEOUT)
        assert ping.late == [(200, "pong")]

    run_chaos(_run())


def test_sse_cancelled_request_mid_stream() -> None:
    """The request task is cancelled while the SSE generator is mid-yield on a
    stalled write; cleanup must still run and nothing hangs.
    """
    cleanup: list[str] = []
    app = _sse_chaos_app(cleanup)
    proto = ChaosProtocol(disconnect_after=3, mode="block")

    async def _run() -> None:
        task = asyncio.create_task(drive_rsgi(app, chaos_scope("/events"), proto))
        assert await wait_until(lambda: proto.stream.blocked.is_set()), "stream never stalled"
        await cancel_and_join(task, timeout=_SSE_TEST_TIMEOUT)
        assert await wait_until(lambda: cleanup), "generator finally never ran"
        assert len(proto.stream.sent) == 3

    run_chaos(_run())


_SSE_E2E_APP = """\
import asyncio

from oxyroute import App, send_sse

app = App()
MARKER = {marker!r}


@app.get("/events")
async def events_handler(protocol):
    async def gen():
        try:
            for i in range(300):
                yield "event-%04d" % i
                await asyncio.sleep(0.005)
        finally:
            with open(MARKER, "a", encoding="utf-8") as fh:
                fh.write("finally\\n")

    return await send_sse(protocol, gen())


@app.get("/health")
async def health() -> str:
    return "ok"
"""


def test_granian_sse_client_disconnect_mid_stream() -> None:
    """E2e chaos run (issue #283) for ``send_sse``: real Granian server over
    TCP; the client reads a few SSE events then closes the socket mid-stream.
    The cleanup marker must appear in the server process, the app must keep
    serving ``/health``, and no unhandled traceback may reach the server log.
    """
    pytest.importorskip("granian")
    logs = granian_disconnect_e2e(_SSE_E2E_APP, client_path="/events", min_bytes=600)
    assert "Traceback" not in logs, f"unhandled traceback in server log:\n{logs}"
