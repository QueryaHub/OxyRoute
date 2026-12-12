"""RFC 9110 Range support in StaticFiles (issue #285).

Covers both transports: the ASGI test transport (``TestClient`` /
``asgi_test_app``, whose protocol lacks ``response_file_range`` and therefore
serves slices via ``response_bytes``) and the RSGI zero-copy branch exercised
with a recording stub protocol plus a real Granian e2e subprocess.
"""

import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Any

import httpx
import pytest
from oxyroute import App, StaticFiles
from oxyroute.testing import TestClient

CONTENT = b"The quick brown fox jumps over the lazy dog. 0123456789"


def _write_data(tmpdir: str) -> None:
    with open(os.path.join(tmpdir, "data.txt"), "wb") as f:
        f.write(CONTENT)


def _make_app(tmpdir: str, **kwargs: Any) -> App:
    _write_data(tmpdir)
    app = App()
    app.mount("/static", StaticFiles(tmpdir, **kwargs))
    return app


def test_no_range_returns_200_with_accept_ranges() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt")
            assert resp.status_code == 200
            assert resp.content == CONTENT
            assert resp.headers["accept-ranges"] == "bytes"
            assert "content-range" not in resp.headers


def test_range_returns_206_with_exact_slice() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt", headers={"Range": "bytes=4-7"})
            assert resp.status_code == 206
            assert resp.content == CONTENT[4:8]
            assert resp.headers["content-range"] == f"bytes 4-7/{len(CONTENT)}"
            assert resp.headers["content-length"] == "4"
            assert resp.headers["accept-ranges"] == "bytes"
            assert resp.headers["content-type"].startswith("text/plain")


def test_open_ended_range_runs_to_eof() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt", headers={"Range": "bytes=43-"})
            assert resp.status_code == 206
            assert resp.content == CONTENT[43:]
            assert resp.headers["content-range"] == f"bytes 43-{len(CONTENT) - 1}/{len(CONTENT)}"


def test_suffix_range_returns_last_n_bytes() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt", headers={"Range": "bytes=-10"})
            assert resp.status_code == 206
            assert resp.content == CONTENT[-10:]
            assert resp.headers["content-range"] == (
                f"bytes {len(CONTENT) - 10}-{len(CONTENT) - 1}/{len(CONTENT)}"
            )


def test_suffix_range_longer_than_file_clamps_to_start() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt", headers={"Range": "bytes=-9999"})
            assert resp.status_code == 206
            assert resp.content == CONTENT


def test_end_beyond_file_clamps_to_last_byte() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt", headers={"Range": "bytes=0-99999"})
            assert resp.status_code == 206
            assert resp.content == CONTENT
            assert resp.headers["content-range"] == f"bytes 0-{len(CONTENT) - 1}/{len(CONTENT)}"


def test_unsatisfiable_range_returns_416() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt", headers={"Range": "bytes=999999-9999999"})
            assert resp.status_code == 416
            assert resp.headers["content-range"] == f"bytes */{len(CONTENT)}"
            assert resp.headers["accept-ranges"] == "bytes"
            assert resp.content == b""


def test_malformed_range_returns_416() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            for bad in ("bytes=abc", "bytes=", "bytes=-0", "bytes=7-3", "bytes=99999-"):
                resp = client.get("/static/data.txt", headers={"Range": bad})
                assert resp.status_code == 416, bad
                assert resp.headers["content-range"] == f"bytes */{len(CONTENT)}"


def test_multiple_ranges_serve_full_body_200() -> None:
    """Documented choice: multi-range headers are not implemented yet -> 200 full body."""
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt", headers={"Range": "bytes=0-1,4-5"})
            assert resp.status_code == 200
            assert resp.content == CONTENT
            assert "content-range" not in resp.headers


def test_range_response_keeps_cache_control() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir, max_age=60)
        with TestClient(app) as client:
            full = client.get("/static/data.txt")
            assert full.headers["cache-control"] == "public, max-age=60"
            assert full.headers["accept-ranges"] == "bytes"
            part = client.get("/static/data.txt", headers={"Range": "bytes=0-3"})
            assert part.status_code == 206
            assert part.headers["cache-control"] == "public, max-age=60"
            assert part.headers["content-range"] == f"bytes 0-3/{len(CONTENT)}"


def test_non_bytes_unit_ignored_serves_full_body() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        app = _make_app(tmpdir)
        with TestClient(app) as client:
            resp = client.get("/static/data.txt", headers={"Range": "items=0-3"})
            assert resp.status_code == 200
            assert resp.content == CONTENT


class _RecordingProtocol:
    """Stand-in for the Granian RSGI protocol: records every response call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, list[tuple[str, str]], Any]] = []

    def response_file(self, status: int, headers: list, file_path: str) -> None:
        self.calls.append(("file", status, headers, file_path))

    def response_file_range(
        self, status: int, headers: list, file_path: str, start: int, end: int
    ) -> None:
        # Granian 2.x RSGI semantics: `end` is the exclusive end offset.
        self.calls.append(("file_range", status, headers, (file_path, start, end)))

    def response_bytes(self, status: int, headers: list, body: bytes) -> None:
        self.calls.append(("bytes", status, headers, body))


def test_rsgi_zero_copy_range_branch() -> None:
    """Protocols with ``response_file_range`` serve 206 straight from the file."""
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_data(tmpdir)
        static = StaticFiles(tmpdir)
        proto = _RecordingProtocol()
        static(proto, path="data.txt", headers={"range": "bytes=4-7"})
        kind, status, headers, arg = proto.calls[0]
        assert (kind, status) == ("file_range", 206)
        file_path, start, end = arg
        assert os.path.basename(file_path) == "data.txt"
        assert (start, end) == (4, 8)  # exclusive end: bytes [4, 8)
        hd = dict(headers)
        assert hd["content-range"] == f"bytes 4-7/{len(CONTENT)}"
        assert hd["content-length"] == "4"
        assert hd["accept-ranges"] == "bytes"


def test_rsgi_zero_copy_full_body_still_uses_response_file() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        _write_data(tmpdir)
        static = StaticFiles(tmpdir)
        proto = _RecordingProtocol()
        static(proto, path="data.txt", headers={"range": "bytes=0-1,4-5"})
        assert proto.calls[0][0] == "file"
        assert proto.calls[0][1] == 200
        assert ("accept-ranges", "bytes") in proto.calls[0][2]


def test_fallback_protocol_reads_slice_via_response_bytes() -> None:
    """Protocols without ``response_file_range`` (test transport) slice in Python."""

    class _NoFileRangeProtocol:
        def __init__(self) -> None:
            self.calls: list[tuple[str, int, list, Any]] = []

        def response_file(self, status: int, headers: list, file_path: str) -> None:
            self.calls.append(("file", status, headers, file_path))

        def response_bytes(self, status: int, headers: list, body: bytes) -> None:
            self.calls.append(("bytes", status, headers, body))

    with tempfile.TemporaryDirectory() as tmpdir:
        _write_data(tmpdir)
        static = StaticFiles(tmpdir)
        proto = _NoFileRangeProtocol()
        static(proto, path="data.txt", headers={"range": "bytes=-5"})
        kind, status, headers, body = proto.calls[0]
        assert (kind, status) == ("bytes", 206)
        assert body == CONTENT[-5:]
        hd = dict(headers)
        assert hd["content-range"] == f"bytes {len(CONTENT) - 5}-{len(CONTENT) - 1}/{len(CONTENT)}"


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_granian_rsgi_static_range_e2e() -> None:
    """Real Granian server: ``_ProtocolWrapper`` -> granian ``response_file_range``."""
    pytest.importorskip("granian")

    d = tempfile.mkdtemp()
    static_dir = os.path.join(d, "static")
    os.makedirs(static_dir)
    with open(os.path.join(static_dir, "data.txt"), "wb") as f:
        f.write(CONTENT)
    app_file = os.path.join(d, "e2e_rsgi_static.py")
    with open(app_file, "w", encoding="utf-8") as f:
        f.write(
            textwrap.dedent(
                f"""\
                from oxyroute import App, StaticFiles

                app = App()
                app.mount("/static", StaticFiles(r"{static_dir}"))
                """
            )
        )
    port = _free_port()
    env = os.environ.copy()
    env["PYTHONPATH"] = d
    cmd: list[str] = [
        sys.executable,
        "-m",
        "granian",
        "e2e_rsgi_static:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--interface",
        "rsgi",
        "--workers",
        "1",
    ]
    proc = subprocess.Popen(
        cmd,
        env=env,
        cwd=d,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 20.0
        last_err: str | None = None
        with httpx.Client(timeout=2.0) as c:
            base = f"http://127.0.0.1:{port}/static/data.txt"
            while time.time() < deadline:
                try:
                    r = c.get(base)
                    if r.status_code == 200 and r.content == CONTENT:
                        break
                except (httpx.HTTPError, OSError) as e:
                    last_err = str(e)
                if proc.poll() is not None:
                    err = proc.stderr.read() if proc.stderr else ""
                    raise AssertionError(
                        f"granian exited early: code={proc.returncode} stderr={err!r} last={last_err!r}"
                    )
                time.sleep(0.05)
            else:
                raise AssertionError(
                    f"server did not become ready. last={last_err!r} "
                    f"stderr={(proc.stderr.read() if proc.stderr else '')!r}"
                )

            r = c.get(base)
            assert r.headers["accept-ranges"] == "bytes"

            r = c.get(base, headers={"Range": "bytes=4-7"})
            assert r.status_code == 206
            assert r.content == CONTENT[4:8]
            assert r.headers["content-range"] == f"bytes 4-7/{len(CONTENT)}"
            assert r.headers["content-length"] == "4"

            r = c.get(base, headers={"Range": "bytes=-5"})
            assert r.status_code == 206
            assert r.content == CONTENT[-5:]

            r = c.get(base, headers={"Range": "bytes=999999-"})
            assert r.status_code == 416
            assert r.headers["content-range"] == f"bytes */{len(CONTENT)}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
