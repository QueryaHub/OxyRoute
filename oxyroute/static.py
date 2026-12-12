import mimetypes
import os
from pathlib import Path
from typing import Any

from oxyroute.exceptions import HTTPException
from oxyroute.streaming import stream_done

# Sentinel returned by `_parse_range_header` when a single range was requested but
# cannot be satisfied (malformed syntax, or start beyond the file size) -> HTTP 416.
_UNSATISFIABLE: str = "unsatisfiable"


def _header_get(headers: Any, name: str) -> str:
    """Best-effort lookup of one request header, lowercase name.

    Works across transports: Granian's RSGI header map, the test transport's
    ``_HeaderView``, and plain dicts all expose ``.get()``; some accept a default
    argument and some do not.
    """
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    try:
        value = getter(name)
    except TypeError:
        try:
            value = getter(name, "")
        except TypeError:
            return ""
    except Exception:
        # Exotic header maps must not break file serving.
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return value.decode("latin-1")
    return ""


def _is_uint(s: str) -> bool:
    """True for ASCII decimal digits only (``"²".isdigit()`` is True but ``int()`` fails)."""
    return s.isascii() and s.isdigit()


def _parse_range_header(value: str, total: int) -> tuple[int, int] | str | None:
    """Parse a single RFC 9110 ``bytes`` range header against ``total`` file bytes.

    Returns:
      - ``(start, end)`` inclusive pair for a satisfiable single range;
      - ``_UNSATISFIABLE`` for a malformed or out-of-bounds range (serve 416);
      - ``None`` to serve the full body: missing/empty header, a non-``bytes``
        unit, or *multiple* ranges. Multi-range responses are treated as
        unsatisfiable for now, so the full body (200) is served instead.
    """
    value = value.strip()
    if not value:
        return None
    unit, sep, spec = value.partition("=")
    if not sep or unit.strip().lower() != "bytes":
        return None
    spec = spec.strip()
    if not spec:
        # `bytes=` with nothing after it is malformed.
        return _UNSATISFIABLE
    if "," in spec:
        # Multiple ranges -> full body (documented choice; multi-range not implemented).
        return None
    if spec.startswith("-"):
        # Suffix range: `bytes=-N` is the last N bytes.
        digits = spec[1:].strip()
        if not _is_uint(digits):
            return _UNSATISFIABLE
        suffix = int(digits)
        if suffix <= 0 or total <= 0:
            return _UNSATISFIABLE
        return (max(total - suffix, 0), total - 1)
    first, sep2, last = spec.partition("-")
    if not sep2 or not _is_uint(first.strip()):
        return _UNSATISFIABLE
    start = int(first.strip())
    if start >= total:
        return _UNSATISFIABLE
    last_s = last.strip()
    if not last_s:
        # Open-ended range: `bytes=N-` runs to the end of the file.
        return (start, total - 1)
    if not _is_uint(last_s):
        return _UNSATISFIABLE
    end = int(last_s)
    if end >= total:
        # RFC 9110 section 14.1.2: clamp an overlong range to the last byte.
        end = total - 1
    if start > end:
        return _UNSATISFIABLE
    return (start, end)


class StaticFiles:
    """
    Serve static files from a directory.

    Can be mounted via:
        app.mount("/static", StaticFiles("static", html=True))

    Single RFC 9110 ``Range`` requests (``bytes=start-end``, ``bytes=start-``,
    ``bytes=-suffix``) are answered with ``206 Partial Content``; ordinary
    responses advertise ``Accept-Ranges: bytes``. Multiple ranges in one header
    are served as a full-body ``200`` (multi-range responses are not implemented
    yet). Unsatisfiable or malformed ranges return ``416`` with
    ``Content-Range: bytes */total``.
    """

    __name__ = "StaticFiles"

    def __init__(
        self,
        directory: str | os.PathLike[str],
        html: bool = False,
        max_age: int | None = None,
    ) -> None:
        self.directory = Path(directory).resolve()
        if not self.directory.is_dir():
            raise RuntimeError(f"Directory {directory} does not exist")
        self.html = html
        self.max_age = max_age

    def __call__(self, protocol: Any, path: str = "", headers: Any = None) -> Any:
        if ".." in path.split("/"):
            raise HTTPException(status_code=403, detail="Forbidden")

        rel_path = path.lstrip("/")
        try:
            target_path = (self.directory / rel_path).resolve()
        except Exception:
            raise HTTPException(status_code=404, detail="Not Found") from None

        try:
            target_path.relative_to(self.directory)
        except ValueError:
            raise HTTPException(status_code=403, detail="Forbidden") from None

        if not target_path.exists() or not target_path.is_file():
            if self.html and (target_path / "index.html").is_file():
                target_path = target_path / "index.html"
            else:
                raise HTTPException(status_code=404, detail="Not Found")

        file_path = str(target_path)
        content_type, _ = mimetypes.guess_type(file_path)
        if content_type is None:
            content_type = "application/octet-stream"

        base_headers: list[tuple[str, str]] = [("content-type", content_type)]
        if self.max_age is not None:
            base_headers.append(("cache-control", f"public, max-age={self.max_age}"))

        total = os.path.getsize(file_path)
        spec = _parse_range_header(_header_get(headers, "range"), total)

        if spec is None:
            # Full body (no Range header, non-bytes unit, or multiple ranges).
            full_headers = [*base_headers, ("accept-ranges", "bytes")]
            if hasattr(protocol, "response_file"):
                # Rust fast path via tokio-fs
                protocol.response_file(200, full_headers, file_path)
                return stream_done()
            # Fallback for Python testing transports without response_file
            with open(file_path, "rb") as f:
                body = f.read()
            protocol.response_bytes(200, full_headers, body)
            return stream_done()

        if spec == _UNSATISFIABLE:
            err_headers = [
                *base_headers,
                ("accept-ranges", "bytes"),
                ("content-range", f"bytes */{total}"),
            ]
            protocol.response_bytes(416, err_headers, b"")
            return stream_done()

        start, end = spec
        count = end - start + 1
        range_headers = [
            *base_headers,
            ("accept-ranges", "bytes"),
            ("content-range", f"bytes {start}-{end}/{total}"),
            ("content-length", str(count)),
        ]
        if hasattr(protocol, "response_file_range"):
            # RSGI zero-copy path: let the server send the slice straight from disk.
            # Granian 2.x takes an exclusive end offset -> pass `start + count`.
            protocol.response_file_range(206, range_headers, file_path, start, start + count)
        else:
            # Fallback for Python testing transports without response_file_range
            with open(file_path, "rb") as f:
                f.seek(start)
                body = f.read(count)
            protocol.response_bytes(206, range_headers, body)
        return stream_done()
