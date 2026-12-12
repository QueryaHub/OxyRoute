"""Test-only ASGI -> RSGI shim used by httpx.ASGITransport in the test suite.

OxyRoute v0.3.0 dropped the runtime ASGI bridge from the package. The unit / integration
tests still drive the app in-process through ``httpx.ASGITransport`` for speed and
isolation; this helper re-uses the same bridge code as a **test fixture only**, so the
production package remains free of ASGI.

Use :func:`build_test_app` (or :func:`asgi_test_app`) on an :class:`oxyroute.App`
instance to obtain an ASGI 3 callable that proxies into the native RSGI dispatch path.

The module also carries the small helpers used by the streaming disconnect chaos
tests (issue #283): :class:`ChaosStream` / :class:`ChaosProtocol` drive the RSGI
``response_stream`` path in-process, while :func:`granian_disconnect_e2e` performs
the same chaos run against a real Granian server subprocess.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from collections.abc import Callable
from typing import Any

import anyio
import httpx

_BLOCKING_LOOP_LOCAL = threading.local()


def _close_blocking_loop_for_current_thread() -> None:
    loop = getattr(_BLOCKING_LOOP_LOCAL, "loop", None)
    if loop is None:
        return
    if not loop.is_closed():
        loop.close()
    _BLOCKING_LOOP_LOCAL.loop = None


class WebSocket:
    """Small ASGI websocket helper retained for a handful of legacy tests."""

    __slots__ = ("_accepted", "_closed", "_connected", "_receive", "_send")

    def __init__(self, receive: Any, send: Any) -> None:
        self._receive = receive
        self._send = send
        self._accepted = False
        self._closed = False
        self._connected = False

    async def accept(self, subprotocol: str | None = None) -> None:
        if self._accepted:
            return
        if not self._connected:
            first = await self._receive()
            t = first.get("type", "")
            if t == "websocket.disconnect":
                self._closed = True
                raise RuntimeError("websocket disconnected before accept")
            if t != "websocket.connect":
                raise RuntimeError(f"unexpected websocket event before accept: {t}")
            self._connected = True
        msg: dict[str, Any] = {"type": "websocket.accept"}
        if subprotocol is not None:
            msg["subprotocol"] = subprotocol
        await self._send(msg)
        self._accepted = True

    async def receive(self) -> dict[str, Any]:
        return await self._receive()

    async def receive_text(self) -> str:
        msg = await self._receive()
        t = msg.get("type", "")
        if t == "websocket.disconnect":
            raise RuntimeError("websocket disconnected")
        if t != "websocket.receive":
            raise RuntimeError(f"unexpected websocket event: {t}")
        text = msg.get("text")
        if text is None:
            raise RuntimeError("expected text websocket frame")
        return str(text)

    async def send_text(self, text: str) -> None:
        if self._closed:
            return
        await self._send({"type": "websocket.send", "text": text})

    async def send_bytes(self, data: bytes) -> None:
        if self._closed:
            return
        await self._send({"type": "websocket.send", "bytes": data})

    async def close(self, code: int = 1000) -> None:
        if self._closed:
            return
        await self._send({"type": "websocket.close", "code": int(code)})
        self._closed = True


def _run_handle_rsgi_blocking(
    app_rsgi: Callable[[Any, Any], Any],
    rscope: Any,
    proto: Any,
) -> None:
    async def _inner() -> None:
        c = app_rsgi(rscope, proto)
        # Native ``handle_rsgi`` may return ``None`` (sync short-circuit: openapi / 4xx) or a Future.
        if c is None or not inspect.isawaitable(c):
            return
        await c

    loop = getattr(_BLOCKING_LOOP_LOCAL, "loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _BLOCKING_LOOP_LOCAL.loop = loop
    asyncio.set_event_loop(loop)
    loop.run_until_complete(_inner())


class _HeaderView:
    __slots__ = ("_d",)

    def __init__(self, d: dict[str, str]) -> None:
        self._d = d

    def get(self, k: str, default: str = "") -> str:
        return self._d.get(k.lower(), default)


def _hdr_from_asgi(raw: list[tuple[bytes, bytes]]) -> _HeaderView:
    d: dict[str, str] = {}
    for k, v in raw:
        dk = k.decode("latin-1").lower()
        d[dk] = v.decode("latin-1")
    return _HeaderView(d)


class _RsgiScope:
    __slots__ = (
        "authority",
        "client",
        "headers",
        "http_version",
        "method",
        "path",
        "proto",
        "query_string",
        "rsgi_version",
        "scheme",
        "server",
    )

    def __init__(
        self,
        scheme: str,
        method: str,
        path: str,
        query_string: str,
        headers: _HeaderView,
    ) -> None:
        self.proto = "http"
        self.http_version = "1.1"
        self.rsgi_version = "1.0"
        self.server = ""
        self.client = ""
        self.scheme = scheme
        self.method = method
        self.path = path
        self.query_string = query_string
        self.headers = headers
        self.authority: str | None = None


def _norm_headers_asgi(
    rsgi_headers: list,
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    for p in rsgi_headers:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            continue
        a, b = p[0], p[1]
        if isinstance(a, str):
            a = a.encode("utf-8")
        if isinstance(b, str):
            b = b.encode("utf-8")
        if isinstance(a, (bytes, bytearray)) and isinstance(b, (bytes, bytearray)):
            out.append((bytes(a), bytes(b)))
    return out


class _RsgiProtocol:
    __slots__ = ("_body", "_loop", "_queue", "_status", "status")

    def __init__(
        self,
        body: bytes,
        queue: asyncio.Queue[dict[str, Any] | None],
        main_loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._body = body
        self._queue = queue
        self._loop = main_loop
        self._status: int | None = None
        self.status = 200

    def _enqueue(self, message: dict[str, Any]) -> None:
        # This method runs from the executor thread that drives the native RSGI
        # dispatcher. Wait until the main loop has actually queued the ASGI
        # message so the final sentinel cannot overtake response.start/body on
        # Python 3.14's event-loop scheduling.
        asyncio.run_coroutine_threadsafe(self._queue.put(message), self._loop).result()

    def __call__(self) -> Any:
        async def _body() -> bytes:
            return self._body

        return _body()

    def response_str(self, status: int, headers: list, body: str) -> None:
        self._status = int(status)
        self.status = int(status)
        b = body.encode("utf-8")
        h = _norm_headers_asgi(headers)
        self._enqueue(
            {
                "type": "http.response.start",
                "status": int(status),
                "headers": h,
            }
        )
        self._enqueue(
            {
                "type": "http.response.body",
                "body": b,
            }
        )

    def response_bytes(self, status: int, headers: list, body: bytes) -> None:
        self._status = int(status)
        self.status = int(status)
        h = _norm_headers_asgi(headers)
        self._enqueue(
            {
                "type": "http.response.start",
                "status": int(status),
                "headers": h,
            }
        )
        self._enqueue(
            {
                "type": "http.response.body",
                "body": body,
            }
        )

    def response_file(self, status: int, headers: list, file: str) -> None:
        async def _read_file() -> bytes:
            async with await anyio.open_file(file, "rb") as f:
                return await f.read()

        body = asyncio.run_coroutine_threadsafe(_read_file(), self._loop).result()
        self.response_bytes(status, headers, body)

    def response_empty(self, status: int, headers: list) -> None:
        self._status = int(status)
        self.status = int(status)
        h = _norm_headers_asgi(headers)
        self._enqueue(
            {
                "type": "http.response.start",
                "status": int(status),
                "headers": h,
            }
        )
        self._enqueue(
            {
                "type": "http.response.body",
            }
        )


def _max_body_bytes() -> int:
    default = 8 * 1024 * 1024
    raw = os.getenv("OXYROUTE_MAX_BODY_BYTES", "").strip()
    if not raw:
        return default
    try:
        n = int(raw)
    except ValueError:
        return default
    if n == 0:
        return 2**63 - 1
    if n < 0:
        return default
    return n


async def asgi_to_rsgi(
    app_rsgi: Callable[[Any, Any], Any],
    app_ws: Callable[[dict[str, Any], Any, Any], Any] | None,
    scope: dict[str, Any],
    receive: Any,
    send: Any,
) -> None:
    st = scope.get("type")
    if st == "websocket":
        if app_ws is None:
            await send({"type": "websocket.close", "code": 1000})
            return
        await app_ws(scope, receive, send)
        return
    if st != "http":
        return
    max_body = _max_body_bytes()
    body = bytearray()
    while True:
        m = await receive()
        t = m.get("type", "")
        if t == "http.request":
            chunk = m.get("body", b"")
            if chunk:
                body.extend(chunk)
                if len(body) > max_body:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 413,
                            "headers": [
                                (b"content-type", b"application/json; charset=utf-8"),
                            ],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b'{"error":"payload too large"}',
                        }
                    )
                    return
            if not m.get("more_body", False):
                break
        elif t == "http.disconnect":
            return
    sch = "https" if scope.get("scheme") in ("https",) else "http"
    path = scope.get("path", "/") or "/"
    method = (scope.get("method", "GET") or "GET").upper()
    qs = scope.get("query_string", b"")
    if isinstance(qs, str):
        qs = qs.encode("utf-8")
    hdrs = _hdr_from_asgi(list(scope.get("headers") or []))
    rscope = _RsgiScope(
        sch,
        method,
        path,
        qs.decode("utf-8") if qs else "",
        hdrs,
    )
    client = scope.get("client")
    if client:
        rscope.client = f"{client[0]}:{client[1]}"
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def _drain_outgoing() -> None:
        while True:
            msg = await queue.get()
            if msg is None:
                return
            await send(msg)

    drain_task = asyncio.create_task(_drain_outgoing())
    proto = _RsgiProtocol(bytes(body), queue, loop)
    run_exc: BaseException | None = None
    try:
        await loop.run_in_executor(
            None,
            _run_handle_rsgi_blocking,
            app_rsgi,
            rscope,
            proto,
        )
    except BaseException as exc:  # includes CancelledError
        run_exc = exc
    finally:
        if not drain_task.done():
            await queue.put(None)
        try:
            await drain_task
        except Exception:
            if run_exc is None:
                raise
    if run_exc is not None:
        raise run_exc


def build_test_app(framework_app: Any) -> Callable[..., Any]:
    """Return an ``async (scope, receive, send)`` ASGI3 callable wrapping the RSGI app.

    Used by tests with ``httpx.ASGITransport(app=build_test_app(my_app))``.
    """

    def _rsgi(s: Any, p: Any) -> Any:
        c = framework_app
        h = getattr(c, "handle_rsgi", None)
        if h is not None and callable(h):
            return h(s, p)
        inner = getattr(c, "_app", c)
        return inner.handle_rsgi(s, p)

    async def _ws(scope: dict[str, Any], receive: Any, send: Any) -> None:
        h = getattr(framework_app, "_handle_asgi_websocket", None)
        if h is None or not callable(h):
            await send({"type": "websocket.close", "code": 1000})
            return
        await h(scope, receive, send)

    async def asgi3(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await asgi_to_rsgi(_rsgi, _ws, scope, receive, send)

    return asgi3


asgi_test_app = build_test_app
"""Alias: ``asgi_test_app(app)`` returns an ASGI3 callable for httpx.ASGITransport."""


class TestClient(httpx.Client):
    """Synchronous test client for OxyRoute apps.

    Wraps the RSGI testing transport and an async httpx client in a background
    thread so it can be used in fully synchronous tests.
    """

    # Not a test class despite the Test* name: stop pytest from trying to
    # collect it (it defines __init__, so it would emit a PytestCollectionWarning).
    __test__ = False

    def __init__(self, app: Any, base_url: str = "http://testserver", **kwargs: Any) -> None:
        self.app = app
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

        transport = httpx.ASGITransport(app=asgi_test_app(app), client=("127.0.0.1", 12345))
        self.async_client = httpx.AsyncClient(transport=transport, base_url=base_url, **kwargs)

        super().__init__(
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
            base_url=base_url,
            **kwargs,
        )

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run_sync(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        resp = self._run_sync(self.async_client.send(request, **kwargs))
        self._run_sync(resp.aread())
        return resp

    def close(self) -> None:
        self._run_sync(self.async_client.aclose())
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()
        super().close()

    def __enter__(self) -> TestClient:
        self._run_sync(self.async_client.__aenter__())
        if hasattr(self.app, "__rsgi_init__"):
            init = self.app.__rsgi_init__()
            if asyncio.iscoroutine(init):
                self._run_sync(init)
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self._run_sync(self.async_client.__aexit__(exc_type, exc_value, traceback))
        if hasattr(self.app, "__rsgi_del__"):
            dele = self.app.__rsgi_del__()
            if asyncio.iscoroutine(dele):
                self._run_sync(dele)
        self.close()
        super().__exit__(exc_type, exc_value, traceback)


# ---------------------------------------------------------------------------
# Chaos helpers: client disconnect during streaming responses (issue #283)
# ---------------------------------------------------------------------------


class ChaosStream:
    """Stub of Granian's RSGI response stream that breaks mid-write.

    Once ``disconnect_after`` chunks have been written, further sends behave as
    configured by ``mode``:

    - ``"pipe"`` raises :exc:`BrokenPipeError` — the server discovers the client
      is gone mid-write;
    - ``"block"`` sets :attr:`blocked` and then never returns — a stalled client;
      the test cancels the request task around it.

    ``disconnect_after=None`` never breaks: every chunk is accepted.
    """

    def __init__(self, *, disconnect_after: int | None = None, mode: str = "pipe") -> None:
        if mode not in ("pipe", "block"):
            raise ValueError("mode must be 'pipe' or 'block'")
        self.disconnect_after = disconnect_after
        self.mode = mode
        self.sent: list[str | bytes] = []
        self.blocked = asyncio.Event()

    async def _write(self, chunk: str | bytes) -> None:
        if self.disconnect_after is not None and len(self.sent) >= self.disconnect_after:
            if self.mode == "pipe":
                raise BrokenPipeError(32, "Broken pipe")
            self.blocked.set()
            await asyncio.get_running_loop().create_future()  # blocks until cancelled
        self.sent.append(chunk)

    async def send_bytes(self, data: bytes) -> None:
        await self._write(bytes(data))

    async def send_str(self, data: str) -> None:
        await self._write(data)


class ChaosProtocol:
    """Minimal RSGI protocol stub exposing ``response_stream`` (Granian-style).

    Drives the incremental streaming path of :func:`oxyroute.stream_text`,
    :func:`oxyroute.stream_bytes`, :func:`oxyroute.stream_jsonl` and
    :func:`oxyroute.send_sse` without a real server. ``response_str`` /
    ``response_bytes`` / ``response_empty`` record the *late* sends — the native
    dispatch's 500 fallback issued when a handler raises mid-stream.
    """

    def __init__(self, *, disconnect_after: int | None = None, mode: str = "pipe") -> None:
        self.stream = ChaosStream(disconnect_after=disconnect_after, mode=mode)
        self.stream_args: tuple[int, list[tuple[str, str]]] | None = None
        self.late: list[tuple[int, object]] = []

    def response_stream(self, status: int, headers: list[tuple[str, str]]) -> ChaosStream:
        self.stream_args = (status, headers)
        return self.stream

    def response_str(self, status: int, headers: list[tuple[str, str]], body: str) -> None:
        self.late.append((status, body))

    def response_bytes(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.late.append((status, bytes(body)))

    def response_empty(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.late.append((status, b""))


def chaos_scope(path: str = "/chaos", method: str = "GET") -> _RsgiScope:
    """Minimal RSGI HTTP scope for driving :meth:`oxyroute.App.handle_rsgi` directly."""
    return _RsgiScope("http", method, path, "", _HeaderView({}))


async def drive_rsgi(app: Any, scope: Any, protocol: Any, *, timeout: float | None = None) -> None:
    """Run ``app.handle_rsgi(scope, protocol)`` to completion.

    The native dispatch may short-circuit synchronously (returning ``None``);
    otherwise the returned coroutine is awaited, optionally guarded by a
    wall-clock ``timeout`` so a hang fails the test instead of blocking CI.
    """
    out = app.handle_rsgi(scope, protocol)
    if out is None or not inspect.isawaitable(out):
        return
    if timeout is None:
        await out
    else:
        await asyncio.wait_for(out, timeout=timeout)


async def cancel_and_join(task: asyncio.Task, *, timeout: float = 5.0) -> None:
    """Cancel a request task and let orphaned inner tasks settle.

    ``pyo3-async-runtimes`` bridges the Python handler coroutine through an inner
    task; cancelling the outer request task drops the bridge but leaves that
    inner task suspended on the stalled stream write. Cancelling the leftovers
    unwinds the generator chain deterministically, so its ``finally`` cleanup
    runs (via the event loop's async-generator finalizer) instead of waiting
    for the garbage collector.
    """
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=timeout)
    except asyncio.CancelledError:
        pass  # expected: the cancellation reaches the request task
    orphans = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    for t in orphans:
        t.cancel()
    if orphans:
        await asyncio.wait(orphans, timeout=timeout)


async def wait_until(
    predicate: Callable[[], bool], *, timeout: float = 2.0, interval: float = 0.01
) -> bool:
    """Poll ``predicate`` until truthy or the wall-clock ``timeout`` expires."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(interval)
    return True


def run_chaos(coro: Any) -> None:
    """``asyncio.run(coro)`` for chaos tests, asserting the run leaves no noise.

    Fails on loop exception-handler events (e.g. ``Task was destroyed but it is
    pending!`` — orphan tasks) or ``RuntimeWarning``s (e.g. never-awaited
    coroutines), which is how orphaned tasks/generators surface.
    """
    loop_errs: list[Any] = []
    caught: list[Any] = []

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        prev = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: loop_errs.append(ctx))
        try:
            await coro
        finally:
            loop.set_exception_handler(prev)

    with warnings.catch_warnings(record=True) as wlist:
        warnings.simplefilter("always")
        asyncio.run(_run())
        caught.extend(wlist)
    assert loop_errs == [], f"loop exception handler fired: {loop_errs}"
    noisy = [str(w.message) for w in caught if issubclass(w.category, RuntimeWarning)]
    assert noisy == [], f"orphan task / pending generator noise: {noisy}"


def _granian_wait_ready(
    proc: subprocess.Popen[str], port: int, ready_path: str, timeout: float
) -> None:
    deadline = time.monotonic() + timeout
    last_err: str | None = None
    while time.monotonic() < deadline:
        time.sleep(0.05)
        try:
            with httpx.Client(timeout=1.0) as client:
                resp = client.get(f"http://127.0.0.1:{port}{ready_path}")
            if resp.status_code == 200:
                return
        except (httpx.HTTPError, OSError) as exc:
            last_err = str(exc)
        if proc.poll() is not None:
            raise AssertionError(f"granian exited early: code={proc.returncode}")
    raise AssertionError(f"granian did not become ready (last={last_err!r})")


def _granian_wait_marker(marker: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(marker):
            with open(marker, encoding="utf-8") as fh:
                if "finally" in fh.read():
                    return
        time.sleep(0.05)
    raise AssertionError("generator cleanup marker never appeared (hung generator?)")


def _rmtree_best_effort(path: str, *, timeout: float = 3.0) -> None:
    """``shutil.rmtree`` with bounded retries for the granian temp dir.

    On Windows a granian worker that outlives its master keeps the log-file
    handle open, so the directory cannot be removed immediately — and
    ``TemporaryDirectory``'s 3.10-era cleanup recurses forever on exactly that
    ``PermissionError``. Retrying briefly converges once the worker exits;
    giving up after ``timeout`` just leaves the dir for the OS to reclaim.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if time.monotonic() >= deadline:
                return
            time.sleep(0.1)


def granian_disconnect_e2e(
    module_src_template: str,
    *,
    client_path: str,
    min_bytes: int,
    module_name: str = "e2e_chaos_app",
    ready_path: str = "/health",
    startup_timeout: float = 20.0,
    marker_timeout: float = 15.0,
) -> str:
    """End-to-end chaos run against a real Granian server subprocess.

    Writes ``module_src_template.format(marker=<cleanup file>)`` into a temp
    directory and starts ``granian <module_name>:app --interface rsgi
    --workers 1``. Once ``GET ready_path`` answers, opens a raw TCP connection to
    ``client_path``, reads ``min_bytes`` of the response and closes the socket
    mid-stream, then asserts inside the driver:

    1. the server-side generator's ``finally`` cleanup ran (the template's
       ``MARKER`` file gains a ``finally`` line within ``marker_timeout``);
    2. the app still serves ``GET ready_path`` after the disconnect.

    Terminates the server (whole process tree on Windows, where ``terminate()``
    would otherwise orphan the worker holding the log file) and returns its
    combined stdout+stderr log so the caller can assert no unhandled traceback
    was emitted.
    """
    d = tempfile.mkdtemp()
    try:
        marker = os.path.join(d, "cleanup.txt")
        app_file = os.path.join(d, f"{module_name}.py")
        with open(app_file, "w", encoding="utf-8") as fh:
            fh.write(module_src_template.format(marker=marker))

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        probe.close()

        env = os.environ.copy()
        env["PYTHONPATH"] = d
        cmd = [
            sys.executable,
            "-m",
            "granian",
            f"{module_name}:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--interface",
            "rsgi",
            "--workers",
            "1",
        ]
        log_path = os.path.join(d, "granian.log")
        with open(log_path, "w+", encoding="utf-8") as lf:
            proc = subprocess.Popen(cmd, env=env, cwd=d, stdout=lf, stderr=lf, text=True)
            try:
                _granian_wait_ready(proc, port, ready_path, startup_timeout)

                # Read part of the stream, then close the connection mid-flight.
                sock = socket.create_connection(("127.0.0.1", port), timeout=10.0)
                try:
                    sock.sendall(f"GET {client_path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
                    received = 0
                    while received < min_bytes:
                        data = sock.recv(65536)
                        if not data:
                            break  # server finished or closed before our fill
                        received += len(data)
                finally:
                    sock.close()

                _granian_wait_marker(marker, marker_timeout)

                with httpx.Client(timeout=2.0) as client:
                    resp = client.get(f"http://127.0.0.1:{port}{ready_path}")
                if resp.status_code != 200:
                    raise AssertionError(f"health check after disconnect: {resp.status_code}")
            finally:
                if os.name == "nt":
                    # Windows has no SIGTERM: ``terminate()`` kills only the
                    # master and orphans the worker, which keeps the log-file
                    # handle open and blocks temp-dir cleanup. Kill the tree.
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        capture_output=True,
                    )
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                elif proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
        # Let a lingering granian worker exit so its final log lines are
        # flushed (and the log file becomes deletable on Windows).
        time.sleep(0.2)
        with open(log_path, encoding="utf-8") as fh:
            return fh.read()
    finally:
        _rmtree_best_effort(d)
