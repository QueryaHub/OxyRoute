"""Query string: percent-decoding and + handling (see issue #2, src/params.rs)."""

from __future__ import annotations

import asyncio
from urllib.parse import quote_plus

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from oxyroute import App
from oxyroute.testing import TestClient, asgi_test_app

# Keep the property suite fast for the 15-job CI matrix: bounded example counts,
# no per-example deadline.
SETTINGS = settings(max_examples=75, deadline=None)


def test_query_value_percent_decoded() -> None:
    app = App()

    @app.get("/echo")
    def echo(**kwargs) -> str:
        return (kwargs.get("query") or {}).get("m", "")

    async def _run() -> None:
        transport = httpx.ASGITransport(app=asgi_test_app(app))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/echo?m=hello%20world")
        assert r.status_code == 200
        assert r.text == "hello world"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Property-based contracts (issue #284) for ``parse_query`` (src/params.rs):
# form_urlencoded semantics — percent-decoding, '+' as space, invalid escapes
# passed through, lossy UTF-8 — asserted on arbitrary generated input.
# ---------------------------------------------------------------------------

_HEX = frozenset("0123456789abcdefABCDEF")

# Arbitrary text (unicode, emoji, NUL, '%'/'+'/'&'/'='); lone surrogates are
# excluded because they have no UTF-8 percent-encoding.
query_text = st.text(st.characters(blacklist_categories=("Cs",)))


def decode_query_component_oracle(raw: str) -> str:
    """Pure-Python mirror of one form_urlencoded component: '+' -> space,
    ``%XX`` (both hex digits) -> byte, anything else passes through verbatim;
    the resulting bytes are then lossily UTF-8 decoded."""
    out = bytearray()
    i = 0
    while i < len(raw):
        c = raw[i]
        if c == "+":
            out.append(0x20)
            i += 1
        elif c == "%" and i + 2 < len(raw) and raw[i + 1] in _HEX and raw[i + 2] in _HEX:
            out.append(int(raw[i + 1 : i + 3], 16))
            i += 3
        else:
            out.extend(c.encode("utf-8"))
            i += 1
    return bytes(out).decode("utf-8", errors="replace")


@pytest.fixture(scope="module")
def query_client():
    app = App()

    @app.get("/echo")
    def echo(**kwargs):
        return {"query": kwargs.get("query")}

    with TestClient(app) as client:
        yield client


@SETTINGS
@given(query_text)
def test_query_value_percent_decoding_round_trips(query_client, value):
    """quote_plus escapes arbitrary unicode / emoji / NUL / '%' / '+' / '&' /
    '=' and parse_query decodes them all back to the original string."""
    resp = query_client.get("/echo?m=" + quote_plus(value))
    assert resp.status_code == 200
    assert resp.json() == {"query": {"m": value}}


@SETTINGS
@given(query_text, query_text)
def test_query_key_and_value_round_trip(query_client, key, value):
    resp = query_client.get("/echo?" + quote_plus(key) + "=" + quote_plus(value))
    assert resp.status_code == 200
    assert resp.json() == {"query": {key: value}}


# Malformed / partial percent-escapes and other raw oddities, unquoted: the
# decoder must pass invalid escapes through, decode valid ones, treat '+' as a
# space, and replace invalid UTF-8 byte sequences.
raw_query_pieces = st.sampled_from(
    [
        "%ZZ",
        "%A",
        "%2",
        "%",
        "a%2",
        "%%",
        "%25",
        "%2F",
        "%zz%41",
        "%c3%28",  # invalid UTF-8 pair -> lossy replacement
        "%C3%A9",  # valid "é"
        "%00",  # NUL
        "+",
        "%7E",
        "%7",  # truncated
        "%4",
        "=",
        "x",
        "0",
        "%ff",  # lone byte -> lossy replacement
    ]
)


@SETTINGS
@given(st.lists(raw_query_pieces, max_size=6))
def test_query_malformed_percent_decoding(query_client, pieces):
    raw = "".join(pieces)
    expected = decode_query_component_oracle(raw)
    resp = query_client.get("/echo?m=" + raw)
    assert resp.status_code == 200
    assert resp.json()["query"]["m"] == expected


def test_query_duplicate_keys_last_wins(query_client):
    resp = query_client.get("/echo?m=a&m=b&m=c")
    assert resp.json() == {"query": {"m": "c"}}


def test_query_without_equals_yields_empty_value(query_client):
    resp = query_client.get("/echo?m")
    assert resp.json() == {"query": {"m": ""}}
