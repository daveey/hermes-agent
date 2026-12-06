"""Literal JSON record editing differential proof; SQLite is a test-only oracle."""
import json
import random
import sqlite3
import struct

import pytest

from persistence.aurora.coordination_cp.json_records import document, edit, scalar


@pytest.mark.parametrize('raw', ['{}', ' { "x" : 1 , "v" : 2 } ',
    '{"v":1,"v":2}', '{"\\u0076":1,"v":2}', '{"x":{"a":[1,2]},"v":3}',
    "{v:'string', x: /*comment*/ +0xFF, nested:[Infinity,NaN,],}",
    '[1,2]', 'true', '0', 'null', '"s"', '{"v":"\\u0061","s":"é"}',
    '{"v":-0,"other":1.00000000000001}', '{"v":3,"auto_claim":1,"auto_claim":2}'])
@pytest.mark.parametrize('op', ['canonical', 'set', 'remove', 'multiple'])
def test_record_edit_literal_text_against_sqlite(raw, op):
    with sqlite3.connect(':memory:') as conn:
        if op == 'canonical':
            expected = conn.execute('SELECT json(?)', (raw,)).fetchone()[0]
            actual = document(raw)[0]
        elif op == 'set':
            expected = conn.execute("SELECT json_set(?, '$.v', ?)", (raw, 'new\nvalue')).fetchone()[0]
            actual = edit(raw, sets=(('v', scalar('new\nvalue')),))
        elif op == 'remove':
            expected = conn.execute("SELECT json_remove(?, '$.v')", (raw,)).fetchone()[0]
            actual = edit(raw, removes=('v',))
        else:
            expected = conn.execute("SELECT json_remove(json_set(?, '$.v', 7, '$.new', json('false')), '$.auto_claim')", (raw,)).fetchone()[0]
            actual = edit(raw, sets=(('v', '7'), ('new', 'false')), removes=('auto_claim',))
    assert actual == expected


def test_real_parameter_format_matches_bundled_json1_runtime():
    rng = random.Random(3451)
    with sqlite3.connect(':memory:') as conn:
        for _ in range(2000):
            value = struct.unpack('>d', rng.getrandbits(64).to_bytes(8, 'big'))[0]
            expected = conn.execute("SELECT json_set('{}', '$.v', ?)", (value,)).fetchone()[0]
            assert edit('{}', sets=(('v', scalar(value)),)) == expected, value


def test_nonfinite_parameter_and_zero_spellings():
    with sqlite3.connect(':memory:') as conn:
        for value in (float('inf'), -float('inf'), float('nan'), 0.0, -0.0, 1.0):
            expected = conn.execute("SELECT json_set('{}', '$.v', ?)", (value,)).fetchone()[0]
            assert edit('{}', sets=(('v', scalar(value)),)) == expected


def test_bound_is_original_container_depth_not_wrapper_depth():
    raw = '{"v":'+ '['*999+'0'+']'*999+'}'
    assert edit(raw, sets=(('new', '1'),)) == raw[:-1]+',"new":1}'
    with pytest.raises(ValueError, match='depth'):
        document('{"v":'+ '['*1000+'0'+']'*1000+'}')
