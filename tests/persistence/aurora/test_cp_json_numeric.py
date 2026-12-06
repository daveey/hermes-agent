"""Test-only SQLite oracle for pure 3.53 number decode and fence spelling."""
from __future__ import annotations

import math
import random
import sqlite3
import struct

import pytest

from persistence.aurora.coordination_cp.json_numeric import json_number, real_text
from persistence.aurora.coordination_cp.routing import _extract, _id_text


@pytest.fixture
def oracle():
    assert sqlite3.sqlite_version_info[:2] == (3, 53), 'This oracle targets supported bundled SQLite3.53; do not certify other historical keys'
    with sqlite3.connect(':memory:') as conn:
        yield conn


def check(oracle, raw):
    expected, text, kind = oracle.execute("SELECT json_extract(?, '$.session_id'), ''||json_extract(?, '$.session_id'), typeof(json_extract(?, '$.session_id'))", ('{"session_id":'+raw+'}',)*3).fetchone()
    actual = json_number(raw)
    assert type(actual) is type(expected), (raw, actual, expected, kind)
    if isinstance(actual, float):
        assert struct.pack('>d', actual) == struct.pack('>d', expected), (raw, actual, expected)
    else:
        assert actual == expected, raw
    assert _id_text(actual) == text, (raw, _id_text(actual), text)
    assert _id_text(_extract('{"session_id":'+raw+'}', 'session_id')) == text, raw


@pytest.mark.parametrize('raw', ['0', '-0', '0.0', '-0.0', '1e16', '1e17', '1e-4', '1e-5',
    '1726165109.7989244', '8100235.881696925', '3500000000000000.2500001',
    '9223372036854775807', '-9223372036854775808', '9223372036854775808', '-9223372036854775809',
    '5e-324', '-5e-324', '2.4703282292062327e-324', '2.4703282292062328e-324',
    '2.2250738585072014e-308', '1.7976931348623157e308', '1.7976931348623159e308',
    '1e999999', '-1e999999', '1e-999999', '-1e-999999', '0e999999',
    '1'+'0'*5000, '0.'+'0'*5000+'1'])
def test_decimal_decode_and_text_edges(oracle, raw):
    check(oracle, raw)


def test_random_finite_float_keys_and_long_decimal_tokens(oracle):
    rng = random.Random(453257)
    count = 0
    for _ in range(12000):
        value = struct.unpack('>d', struct.pack('>Q', rng.getrandbits(64)))[0]
        if math.isfinite(value):
            check(oracle, repr(value))
            assert real_text(value) == oracle.execute("SELECT ''||?", (value,)).fetchone()[0]
            count += 1
    for _ in range(8000):
        digits = ''.join(str(rng.randrange(10)) for _ in range(rng.randrange(1, 80)))
        split = rng.randrange(1, len(digits)+1)
        token = str(int(digits[:split])) + '.' + (digits[split:] or '0') + 'e' + str(rng.randrange(-400, 401))
        check(oracle, ('-' if rng.randrange(2) else '')+token)
    assert count > 11000


def test_nan_cannot_be_numeric_fence():
    with pytest.raises(ValueError, match='NULL'):
        real_text(math.nan)
