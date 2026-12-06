"""Disposable JSON1 oracle for the SQL-free JSON5 extractor, not a runtime."""
from __future__ import annotations

import itertools
import json
import sqlite3

import pytest

from persistence.aurora.coordination_cp.json_extract import extract
from persistence.aurora.coordination_cp.routing import _valid_extract


@pytest.fixture
def oracle():
    with sqlite3.connect(':memory:') as conn:
        yield conn


VALUES = ["'s'", '"s"', r"'a\v\x41'", r"'a\0b'", "'a\\\nb'", r"'quote\'and\"'",
    r'"a\u002fb\/c"', '0x10', '-0xff', '+0xffffffffffffffff', '0x8000000000000000',
    '+.5', '-.5', '1.', '1.e2', '+2', '-0.0', 'Infinity', '-Infinity', '+Inf', 'nan', 'qNaN', 'sNaN',
    'null', 'true', 'false', '[1.,+2,0x10,NaN,Infinity]', "{foo:1,'a':'x',}",
    '[ /*hi*/ 1e+2, 1.0, ]', r'{"a\u002fb\/c":"x\u0061"}',
    '{"duplicate":1,"duplicate":2}', r"['a\x41','b\v','c\0','d\'']", '[]', '{}']


@pytest.mark.parametrize('value,label,spaces', itertools.product(VALUES,
    ['session_id', '"session_id"', "'session_id'"], ['', ' /*comment*/ ', '\u00a0']))
def test_json5_and_container_token_parity(oracle, value, label, spaces):
    raw = '{'+spaces+label+spaces+':'+spaces+value+spaces+',}'
    expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
    assert extract(raw, 'session_id') == expected, (raw, expected)
    assert _valid_extract(raw, 'session_id') is None


@pytest.mark.parametrize('raw', ["{'session_id':'first',session_id:'second'}", r'{"session_\u0069d":"s"}',
    ' /* hi */ {session_id: "s"} // end', '{foo:"s",session_id:"wanted"}',
    '[]', 'null', '3', '"s"'])
def test_duplicate_escaped_labels_and_document_validation(oracle, raw):
    expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
    assert extract(raw, 'session_id') == expected


@pytest.mark.parametrize('raw', ['{session_id:00}', '{session_id:01}', '{session_id:0x10000000000000000}',
    r"{session_id:'a\q'}", r"{session_id:'a\01'}", '{session_id:1,,}', '{session_id:1} trailing',
    '{session_id:1, bad:}', '{session_id:1 /*}', '{session_id:1 /*valid*/ bad}', '{session_id:NaNx}',
    '{session_id:1, 1invalid:2}', '{session_id:[1 2]}', '{session_id:1e}', '{session_id:--1}'])
def test_malformed_document_even_after_matched_property(oracle, raw):
    with pytest.raises(sqlite3.Error):
        oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()
    with pytest.raises((ValueError, IndexError)):
        extract(raw, 'session_id')


@pytest.mark.parametrize('value', [None, True, False, 'é " \\ ', 3, 1.23456,
    {'a': '🌊', 'b': [True, 1e20, None, '\u0000']}, [1, {'x': 'a'}]])
def test_strict_json_containers_preserve_token_text(oracle, value):
    raw = json.dumps({'session_id': value}, ensure_ascii=True, indent=2)
    expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
    assert extract(raw, 'session_id') == expected


def test_byte_whitespace_nul_labels_and_signed_nan_oracle(oracle):
    cases = []
    for code in range(256):
        char = chr(code)
        cases.extend([char+'{session_id:1}', '{'+char+'session_id:1}',
                      '{session_id:'+char+'1}', '{session_id:1}'+char])
    cases += [r'{session_\u0069d:"s"}', '{session_id:1}\x00ignored']
    for value in ['+NaN', '-NaN', '+sNaN', '-qNaN']:
        cases.extend(['{session_id:'+value+'}', '{session_id:['+value+']}'])
    for raw in cases:
        try:
            expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
        except sqlite3.Error:
            with pytest.raises((ValueError, IndexError)):
                extract(raw, 'session_id')
        else:
            assert extract(raw, 'session_id') == expected, repr(raw)


@pytest.mark.parametrize('depth', [0, 1, 100, 998, 999, 1000, 1001])
@pytest.mark.parametrize('selected', [True, False])
def test_exact_json1_depth_without_python_recursion(oracle, depth, selected):
    key = 'session_id' if selected else 'other'
    raw = '{'+key+':'+'['*depth+'0'+']'*depth+'}'
    if depth >= 1000:
        with pytest.raises(sqlite3.Error):
            oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,))
        with pytest.raises(ValueError, match='JSON depth'):
            extract(raw, 'session_id')
    else:
        expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
        assert extract(raw, 'session_id') == expected


@pytest.mark.parametrize('selected', [True, False])
def test_deep_large_leaf_has_no_repeated_subtree_copies(selected):
    import tracemalloc

    leaf = 'x'*100_000
    key = 'session_id' if selected else 'other'
    raw = '{'+key+':'+'['*900+'"'+leaf+'"'+']'*900+'}'
    tracemalloc.start()
    try:
        result = extract(raw, 'session_id')
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == ('['*900+'"'+leaf+'"'+']'*900 if selected else None)
    assert peak < len(raw)*12+1_000_000, peak


@pytest.mark.parametrize('raw', [
    '{session_id:[1,], other:2}', '{session_id:{a:1,}, other:2}',
    '{session_id:[[],{},[1,],{a:2,},],session_id:9}',
    '{session_id:null,session_id:[3]}', '{session_id:{},session_id:3}',
    '{other:{session_id:1},session_id:[2]}',
    '{session_id:1,other:[[[[[0]]]]],bad:[1,,]}',
])
def test_iterative_frames_duplicates_and_nested_trailing_commas(oracle, raw):
    try:
        expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
    except sqlite3.Error:
        with pytest.raises(ValueError):
            extract(raw, 'session_id')
    else:
        assert extract(raw, 'session_id') == expected


@pytest.mark.parametrize('code', range(1, 32))
@pytest.mark.parametrize('quote', ['"', "'"])
@pytest.mark.parametrize('container', [False, True])
def test_json5_raw_string_controls_and_strict_rejection(oracle, code, quote, container):
    value = quote+'a'+chr(code)+'b'+quote
    if container:
        value = '['+value+']'
    raw = '{session_id:'+value+'}'
    expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
    assert extract(raw, 'session_id') == expected
    with pytest.raises(ValueError):
        extract(raw, 'session_id', strict=True)


@pytest.mark.parametrize('label', [r'\u0031abc', r'\u0020', r'\u0022', r'\u0000', r'\u005c'])
@pytest.mark.parametrize('before', [True, False])
def test_escaped_json5_identifier_start_not_revalidated_after_decode(oracle, label, before):
    fields = [label+':2', 'session_id:1']
    raw = '{'+','.join(fields if before else reversed(fields))+'}'
    expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
    assert extract(raw, 'session_id') == expected


@pytest.mark.parametrize('label', [r'\u0061', r'\u0031abc', r'\u0020', r'\u0022', r'\u0000', r'\u005c'])
def test_nested_escaped_json5_labels_keep_literal_token_spellings(oracle, label):
    raw = '{session_id:{'+label+':1}}'
    expected = oracle.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0]
    assert extract(raw, 'session_id') == expected


@pytest.mark.parametrize('depth', [998, 999])
def test_strict_depth_and_raw_controls_do_not_depend_on_python_json_recursion(oracle, depth):
    raw = '{"session_id":'+'['*depth+'0'+']'*depth+'}'
    assert oracle.execute('SELECT json_valid(?)', (raw,)).fetchone()[0] == 1
    assert extract(raw, 'session_id', strict=True) == '['*depth+'0'+']'*depth
    for code in range(1, 32):
        raw = '{"session_id":"a'+chr(code)+'b"}'
        assert oracle.execute('SELECT json_valid(?)', (raw,)).fetchone()[0] == 0
        with pytest.raises(ValueError):
            extract(raw, 'session_id', strict=True)
