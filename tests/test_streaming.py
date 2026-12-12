"""Streaming response helpers (``oxyroute.streaming``).

Includes the client-disconnect chaos coverage from issue #283: the in-process
tests drive :meth:`oxyroute.App.handle_rsgi` against a Granian-style protocol
stub (deterministic disconnect points, no randomness), while
``test_granian_stream_client_disconnect_mid_stream`` runs the same chaos against
a real Granian server over TCP.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from oxyroute import App, stream_bytes, stream_jsonl, stream_text
from oxyroute.testing import (
    ChaosProtocol,
    TestClient,
    cancel_and_join,
    chaos_scope,
    drive_rsgi,
    granian_disconnect_e2e,
    run_chaos,
    wait_until,
)


def test_stream_text():
    app = App()

    @app.get("/text")
    async def text_handler(protocol):
        def _iter():
            yield "hello"
            yield " "
            yield "world"

        return await stream_text(protocol, _iter())

    with TestClient(app) as client:
        resp = client.get("/text")
        assert resp.status_code == 200
        assert resp.text == "hello world"
        assert resp.headers["content-type"] == "text/plain; charset=utf-8"


def test_stream_bytes():
    app = App()

    @app.get("/bytes")
    async def bytes_handler(protocol):
        def _iter():
            yield b"123"
            yield b"456"

        return await stream_bytes(protocol, _iter(), status=201, headers=[("x-custom", "foo")])

    with TestClient(app) as client:
        resp = client.get("/bytes")
        assert resp.status_code == 201
        assert resp.content == b"123456"
        assert resp.headers["content-type"] == "application/octet-stream"
        assert resp.headers["x-custom"] == "foo"


def test_stream_jsonl():
    app = App()

    @app.get("/jsonl")
    async def jsonl_handler(protocol):
        def _iter():
            yield {"id": 1, "name": "foo"}
            yield {"id": 2, "name": "bar"}

        return await stream_jsonl(protocol, _iter())

    with TestClient(app) as client:
        resp = client.get("/jsonl")
        assert resp.status_code == 200
        assert resp.text == '{"id": 1, "name": "foo"}\n{"id": 2, "name": "bar"}\n'
        assert resp.headers["content-type"] == "application/x-ndjson; charset=utf-8"


def test_stream_async_iter():
    app = App()

    @app.get("/async")
    async def async_handler(protocol):
        async def _iter():
            yield "async"
            yield " "
            yield "iter"

        return await stream_text(protocol, _iter())

    with TestClient(app) as client:
        resp = client.get("/async")
        assert resp.status_code == 200
        assert resp.text == "async iter"


# ---------------------------------------------------------------------------
# Chaos: abrupt client disconnect mid-stream (issue #283)
# ---------------------------------------------------------------------------

_N_CHUNKS = 8
# Deterministic disconnect points (chunk indices) so CI runs are reproducible.
_DISCONNECT_POINTS = (0, 1, 3, 7)
_TEST_TIMEOUT = 5.0


def _chaos_chunks(kind: str, n: int) -> list:
    if kind == "bytes":
        return [f"chunk-{i}".encode() for i in range(n)]
    if kind == "jsonl":
        return [{"id": i} for i in range(n)]
    return [f"chunk-{i}" for i in range(n)]


def _chaos_app(kind: str, cleanup: list) -> App:
    """App whose ``/chaos`` route streams ``_N_CHUNKS`` items via ``kind``'s helper.

    The generator appends to ``cleanup`` in its ``finally`` so tests can assert
    the cleanup block ran after the disconnect. ``/ping`` is a plain route used
    to verify the app keeps serving subsequent requests afterwards.
    """
    app = App()
    helper = {"bytes": stream_bytes, "jsonl": stream_jsonl, "text": stream_text}[kind]
    chunks = _chaos_chunks(kind, _N_CHUNKS)

    @app.get("/chaos")
    async def chaos_handler(protocol):
        async def gen():
            try:
                for chunk in chunks:
                    yield chunk
            finally:
                cleanup.append("finally")

        return await helper(protocol, gen())

    @app.get("/ping")
    async def ping_handler() -> str:
        return "pong"

    return app


@pytest.mark.parametrize("kind", ("text", "bytes", "jsonl"))
@pytest.mark.parametrize("disconnect_at", _DISCONNECT_POINTS)
def test_stream_broken_pipe_mid_yield(kind: str, disconnect_at: int) -> None:
    """The client's connection dies mid-write (broken pipe on ``send``).

    Asserts: the dispatch completes without hanging (wall-clock guard inside
    :func:`~oxyroute.testing.drive_rsgi`), exactly ``disconnect_at`` chunks
    reached the stream, the generator's ``finally`` cleanup ran, the handler
    error was absorbed by the native dispatch's 500 fallback, and the app
    still serves subsequent requests.
    """
    cleanup: list[str] = []
    app = _chaos_app(kind, cleanup)
    proto = ChaosProtocol(disconnect_after=disconnect_at, mode="pipe")

    async def _run() -> None:
        await drive_rsgi(app, chaos_scope("/chaos"), proto, timeout=_TEST_TIMEOUT)
        assert await wait_until(lambda: cleanup), f"generator finally never ran ({kind})"
        assert len(proto.stream.sent) == disconnect_at
        assert [status for status, _ in proto.late] == [500]
        ping = ChaosProtocol()
        await drive_rsgi(app, chaos_scope("/ping"), ping, timeout=_TEST_TIMEOUT)
        assert ping.late == [(200, "pong")]

    run_chaos(_run())


@pytest.mark.parametrize("kind", ("text", "bytes", "jsonl"))
def test_stream_cancelled_request_mid_yield(kind: str) -> None:
    """The request task is cancelled while the generator is mid-yield and the
    write is stalled on a dead client; cleanup must still run and nothing hangs.
    """
    cleanup: list[str] = []
    app = _chaos_app(kind, cleanup)
    proto = ChaosProtocol(disconnect_after=3, mode="block")

    async def _run() -> None:
        task = asyncio.create_task(drive_rsgi(app, chaos_scope("/chaos"), proto))
        assert await wait_until(lambda: proto.stream.blocked.is_set()), "stream never stalled"
        await cancel_and_join(task, timeout=_TEST_TIMEOUT)
        assert await wait_until(lambda: cleanup), f"generator finally never ran ({kind})"
        assert len(proto.stream.sent) == 3

    run_chaos(_run())


@pytest.mark.parametrize("kind", ("text", "bytes", "jsonl"))
def test_stream_full_delivery_without_disconnect(kind: str) -> None:
    """Control: without a disconnect every chunk is delivered and cleanup runs
    on natural generator exhaustion (also guards the chaos harness itself).
    """
    cleanup: list[str] = []
    app = _chaos_app(kind, cleanup)
    proto = ChaosProtocol()  # disconnect_after=None: the stream never breaks

    async def _run() -> None:
        await drive_rsgi(app, chaos_scope("/chaos"), proto, timeout=_TEST_TIMEOUT)
        assert len(proto.stream.sent) == _N_CHUNKS
        assert cleanup == ["finally"]
        assert proto.late == []  # stream_done marker: dispatch sends nothing extra
        expected = _chaos_chunks(kind, _N_CHUNKS)
        if kind == "jsonl":
            assert [json.loads(line) for line in proto.stream.sent] == expected
        else:
            assert proto.stream.sent == expected

    run_chaos(_run())


_STREAM_E2E_APP = """\
import asyncio

from oxyroute import App, stream_text

app = App()
MARKER = {marker!r}


@app.get("/stream")
async def stream_handler(protocol):
    async def gen():
        try:
            for i in range(400):
                yield ("chunk-%04d " * 16) % ((i,) * 16)
                await asyncio.sleep(0.005)
        finally:
            with open(MARKER, "a", encoding="utf-8") as fh:
                fh.write("finally\\n")

    return await stream_text(protocol, gen())


@app.get("/health")
async def health() -> str:
    return "ok"
"""


def test_granian_stream_client_disconnect_mid_stream() -> None:
    """E2e chaos run (issue #283): real Granian server over TCP; the client
    reads a few chunks then closes the socket mid-stream.

    :func:`~oxyroute.testing.granian_disconnect_e2e` waits for readiness,
    performs the partial read + close, and asserts the generator's ``finally``
    cleanup marker appeared in the server process and that the app still serves
    ``/health`` afterwards. Here we add the log check: no unhandled traceback.
    """
    pytest.importorskip("granian")
    logs = granian_disconnect_e2e(_STREAM_E2E_APP, client_path="/stream", min_bytes=600)
    assert "Traceback" not in logs, f"unhandled traceback in server log:\n{logs}"
