from urllib.parse import quote

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from oxyroute import App
from oxyroute.testing import TestClient

# Keep the property suite fast for the 15-job CI matrix: bounded example counts,
# no per-example deadline (the native dispatch + thread-per-client can jitter).
SETTINGS = settings(max_examples=75, deadline=None)


def test_path_parameter_coercion():
    app = App()

    @app.get("/items/:val")
    def get_item(val: object):
        return {"val": val, "type": type(val).__name__}

    with TestClient(app) as client:
        # Exact integer
        resp = client.get("/items/42")
        assert resp.status_code == 200
        assert resp.json() == {"val": 42, "type": "int"}

        resp = client.get("/items/0")
        assert resp.status_code == 200
        assert resp.json() == {"val": 0, "type": "int"}

        resp = client.get("/items/-10")
        assert resp.status_code == 200
        assert resp.json() == {"val": -10, "type": "int"}

        # Leading zeros preserved as string
        resp = client.get("/items/0123")
        assert resp.status_code == 200
        assert resp.json() == {"val": "0123", "type": "str"}

        resp = client.get("/items/007")
        assert resp.status_code == 200
        assert resp.json() == {"val": "007", "type": "str"}

        resp = client.get("/items/00")
        assert resp.status_code == 200
        assert resp.json() == {"val": "00", "type": "str"}

        # Float
        resp = client.get("/items/3.14")
        assert resp.status_code == 200
        assert resp.json() == {"val": 3.14, "type": "float"}

        resp = client.get("/items/-0.5")
        assert resp.status_code == 200
        assert resp.json() == {"val": -0.5, "type": "float"}

        # Non-numeric / specials preserved as string
        resp = client.get("/items/nan")
        assert resp.status_code == 200
        assert resp.json() == {"val": "nan", "type": "str"}

        resp = client.get("/items/inf")
        assert resp.status_code == 200
        assert resp.json() == {"val": "inf", "type": "str"}

        resp = client.get("/items/+42")
        assert resp.status_code == 200
        assert resp.json() == {"val": "+42", "type": "str"}

        # Boolean
        resp = client.get("/items/true")
        assert resp.status_code == 200
        assert resp.json() == {"val": True, "type": "bool"}

        resp = client.get("/items/false")
        assert resp.status_code == 200
        assert resp.json() == {"val": False, "type": "bool"}


def test_wildcard_path_param_is_never_coerced():
    """issue #212: a `*rest` catch-all always stays `str`, even for numeric-looking /
    boolean-looking segments — only single-segment `:name` params get schema-lite coercion."""
    app = App()

    @app.get("/files/*rest")
    def get_file(rest):
        return {"rest": rest, "type": type(rest).__name__}

    with TestClient(app) as client:
        for value, expected in [
            ("42", "42"),
            ("true", "true"),
            ("3.14", "3.14"),
            ("a/b/42", "a/b/42"),
        ]:
            resp = client.get(f"/files/{value}")
            assert resp.status_code == 200
            assert resp.json() == {"rest": expected, "type": "str"}


# ---------------------------------------------------------------------------
# Property-based contracts (issue #284). The coercion rules below are a
# pure-Python mirror of ``value_for_path_param`` in src/params.rs; the
# properties assert the *contract* (type + value) for arbitrary generated
# segments rather than snapshotting individual outputs.
# ---------------------------------------------------------------------------

_ASCII_DIGITS = frozenset("0123456789")


def _is_int_literal(s: str) -> bool:
    """Mirror of ``is_valid_integer_literal``: optional '-', ASCII digits only,
    no leading zeros (except the single "0"), and "-0" is not a literal."""
    digits = s[1:] if s.startswith("-") else s
    if not digits or not digits.isascii() or not all(c in _ASCII_DIGITS for c in digits):
        return False
    if len(digits) > 1 and digits[0] == "0":
        return False
    if s.startswith("-") and digits == "0":
        return False
    return True


def _is_float_literal(s: str) -> bool:
    """Mirror of ``is_valid_float_literal``: optional '-', exactly one '.',
    both parts non-empty ASCII digits, no leading zeros in the integer part.
    No exponent / sign-in-fraction support."""
    digits = s[1:] if s.startswith("-") else s
    parts = digits.split(".")
    if len(parts) != 2:
        return False
    int_part, frac_part = parts
    if not int_part or not frac_part:
        return False
    if len(int_part) > 1 and int_part[0] == "0":
        return False
    return all(c in _ASCII_DIGITS for c in int_part) and all(c in _ASCII_DIGITS for c in frac_part)


def coerce_oracle(s: str) -> object:
    """Mirror of ``value_for_path_param``: bool for exact "true"/"false",
    int when int-shaped *and* inside the i64 range (bigger literals stay str),
    float when float-shaped, str otherwise."""
    if s == "true":
        return True
    if s == "false":
        return False
    if _is_int_literal(s):
        n = int(s)
        if -(2**63) <= n < 2**63:
            return n
    if _is_float_literal(s):
        return float(s)
    return s


def oracle_type(value: object) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return "str"


# One path segment: arbitrary unicode, emoji, and NUL bytes (NUL survives the
# round trip as %00). "/" is excluded because a decoded slash splits the segment
# before routing — covered separately by the %2F tests below; lone surrogates
# are excluded because they have no UTF-8 percent-encoding.
segment_text = st.text(st.characters(blacklist_characters="/", blacklist_categories=("Cs",)))


def quote_segment(s: str) -> str:
    """Percent-encode one path segment for round-tripping.

    ``quote`` leaves ``.`` unescaped, and a bare ``.``/``..`` segment would be
    removed by URL dot-segment normalization before routing, so dots are
    escaped too; ``%2E`` decodes back to ``.`` in the handler.
    """
    return quote(s, safe="").replace(".", "%2E")


# Edge-case numbers from the issue: leading zeros, signs, hex-ish, scientific
# notation, whitespace, and ints exceeding even 128-bit range.
edge_numbers = st.sampled_from(
    [
        "0",
        "00",
        "0123",
        "007",
        "1e10",
        "1E10",
        "-0",
        "+0",
        "+42",
        " 1",
        "0x10",
        "  42  ",
        "1" + "0" * 40,  # 41 digits — beyond even 128-bit range -> stays str
        "9223372036854775807",  # i64::MAX
        "9223372036854775808",  # i64::MAX + 1 -> stays str
        "-9223372036854775808",  # i64::MIN
        "-9223372036854775809",  # i64::MIN - 1 -> stays str
        "3.14",
        "-0.5",
        "-0.0",
        ".5",
        "5.",
        "01.5",
        "1.0e5",
        "nan",
        "inf",
        "true",
        "false",
        "True",
        "4_2",
        "１２３",  # fullwidth digits: not ASCII -> stays str  # noqa: RUF001
        "١٢٣",  # Arabic-Indic digits: not ASCII -> stays str
        "%ZZ",
        "%A",
        "%2",
        "%",
        "a%2",
    ]
)


@pytest.fixture(scope="module")
def coercion_client():
    app = App()

    @app.get("/items/:val")
    def get_item(val: object):
        return {"val": val, "type": type(val).__name__}

    @app.get("/files/*rest")
    def get_file(rest: str):
        return {"rest": rest, "type": type(rest).__name__}

    with TestClient(app) as client:
        yield client


@SETTINGS
@given(st.one_of(edge_numbers, segment_text))
def test_path_coercion_matches_oracle(coercion_client, segment):
    """int params coerce to int exactly when the value is int-shaped (and fits
    i64), float params likewise, wildcard/specials stay str — and the parser
    never panics or raises for any generated segment."""
    resp = coercion_client.get("/items/" + quote_segment(segment))
    if segment == "":
        # An empty segment never matches a single `:val` param (404), so there
        # is nothing to coerce (see test_empty_segment_does_not_match_single_param).
        assert resp.status_code == 404
        return
    assert resp.status_code == 200, segment
    expected = coerce_oracle(segment)
    got = resp.json()
    assert got["type"] == oracle_type(expected), segment
    assert got["val"] == expected, segment


@SETTINGS
@given(st.lists(segment_text, min_size=1, max_size=4))
def test_wildcard_param_stays_str_and_round_trips(coercion_client, parts):
    """issue #212 contract under generated input: `*rest` is never coerced and
    percent-decoding round-trips exactly (unicode, emoji, NUL, %, +, ...)."""
    rest_decoded = "/".join(parts)
    path = "/files/" + "/".join(quote_segment(p) for p in parts)
    resp = coercion_client.get(path)
    if not rest_decoded:
        # `*rest` requires a non-empty remainder: a bare "/files/" 404s rather
        # than matching with an empty string param.
        assert resp.status_code == 404
        return
    assert resp.status_code == 200
    got = resp.json()
    assert got["type"] == "str"
    assert got["rest"] == rest_decoded


@pytest.mark.parametrize(
    ("raw", "decoded"),
    [
        ("%ZZ", "%ZZ"),  # invalid escape: passes through verbatim
        ("%A", "%A"),  # truncated hex
        ("%2", "%2"),
        ("%", "%"),
        ("a%2", "a%2"),
        ("%25ZZ", "%ZZ"),  # valid escape decodes, junk stays
        ("%%41", "%A"),  # literal '%' then %41 -> 'A'
        ("%zz%41", "%zzA"),
    ],
)
def test_malformed_percent_encoding_in_path(coercion_client, raw, decoded):
    resp = coercion_client.get("/items/" + raw)
    assert resp.status_code == 200
    assert resp.json() == {"val": decoded, "type": "str"}


def test_encoded_slash_inside_vs_across_segments(coercion_client):
    """%2F decodes to a real "/" before matchit sees the path: inside a single
    `:val` segment it splits the segment (404), the wildcard rejoins it."""
    assert coercion_client.get("/items/a%2Fb").status_code == 404
    got = coercion_client.get("/files/a%2Fb").json()
    assert got == {"rest": "a/b", "type": "str"}
    got = coercion_client.get("/files/a%2Fb/c").json()
    assert got == {"rest": "a/b/c", "type": "str"}


def test_empty_segment_does_not_match_single_param(coercion_client):
    """A trailing empty segment 404s rather than coercing "" into anything."""
    assert coercion_client.get("/items/").status_code == 404
