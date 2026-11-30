"""Bulk serialization must retain compiler identity and fail closed on forgeries."""
import marshal
import os
from pathlib import Path
import struct
import subprocess
import sys

import pytest

from hermes_cli import code_attestation_cache as cache


def test_module_digest_uses_one_bulk_serialization(monkeypatch):
    code = compile('\n'.join(f'x{i} = {i}' for i in range(100)), '/bulk.py', 'exec')
    original = marshal.dumps
    calls = []

    def dumps(value, version):
        calls.append(version)
        return original(value, version)

    monkeypatch.setattr(cache.marshal, 'dumps', dumps)
    cache.code_digest(code)
    assert len(calls) == 1


@pytest.mark.parametrize('left,right', [
    (slice(1, 2, None), ('slice', 1, 2, None)),
    (frozenset((1, 2)), ('frozenset', (1, 2))),
    ((1, 2), ('tuple', (1, 2))),
    (True, 1), (1, 1.0), (0.0, -0.0),
    (complex(0.0, 0.0), complex(0.0, -0.0)),
    (struct.unpack('!d', bytes.fromhex('7ff8000000000001'))[0],
     struct.unpack('!d', bytes.fromhex('7ff8000000000002'))[0]),
])
def test_native_encoding_distinguishes_constant_types_and_bits(left, right):
    code = compile('x=1', '/constants.py', 'exec')
    assert cache.code_digest(code.replace(co_consts=(left,))) != cache.code_digest(code.replace(co_consts=(right,)))


@pytest.mark.parametrize('value', [bytearray(b'payload'), memoryview(b'payload'), [1], {1}, {'x': 1}])
def test_native_buffer_or_container_cannot_impersonate_a_compiler_constant(value):
    code = compile('x=1', '/constants.py', 'exec').replace(co_consts=(value,))
    with pytest.raises(ValueError, match='uncacheable constant'):
        cache.code_digest(code)


def test_nested_fields_and_literal_code_lookalike_do_not_collide():
    code = compile('def work(x):\n    return x[1:3]\n', '/nested.py', 'exec')
    nested = code.co_consts[0]
    forged = nested.replace(co_filename='/forged.py')
    assert cache.code_digest(code) != cache.code_digest(code.replace(co_consts=(forged, None)))
    assert cache.code_digest(code) != cache.code_digest(code.replace(co_consts=(('code', nested), None)))
    # Slice normalization cannot flatten a real tuple constant at any depth.
    assert cache._digest((slice(1, 3),)) != cache._digest((('slice', None, 1, 3),))


@pytest.mark.parametrize('field,value', [
    ('co_argcount', 1), ('co_posonlyargcount', 0), ('co_kwonlyargcount', 0),
    ('co_varnames', ('changed', 'y', 'z')), ('co_freevars', ('free',)), ('co_cellvars', ('cell',)),
])
def test_native_code_encoding_covers_argument_and_closure_fields(field, value):
    code = compile('def f(x, /, y, *, z):\n    return x + y + z\n', '/function.py', 'exec').co_consts[0]
    assert cache.code_digest(code) != cache.code_digest(code.replace(**{field: value}))


def test_native_digest_ignores_sharing_interning_and_hash_seed(tmp_path):
    script = tmp_path / 'digest_probe.py'
    script.write_text('''import sys
sys.path.insert(0, sys.argv[1])
from hermes_cli.code_attestation_cache import code_digest
source = 'def f(x):\\n    return (x[1:3], {"aa", "bb", "cc"})\\n'
code = compile(source, '/sharing.py', 'exec')
print(code_digest(code))
s = 'not-an-interned-string-with-unique-value'
a = s.encode().decode()
b = s.encode().decode()
assert a == b and a is not b
print(code_digest(code.replace(co_consts=((a, a), None))))
print(code_digest(code.replace(co_consts=((a, b), None))))
''')
    outputs = [subprocess.check_output([sys.executable, str(script), str(Path(cache.__file__).parents[1])],
               env={**os.environ, 'PYTHONHASHSEED': seed}, text=True).splitlines()
               for seed in ('1', '2', 'random')]
    assert all(output == outputs[0] for output in outputs)
    assert outputs[0][1] == outputs[0][2]


def test_frozenset_keeps_distinct_equal_bit_nan_members():
    bits = bytes.fromhex('7ff8000000000001')
    left, right = struct.unpack('!d', bits)[0], struct.unpack('!d', bits)[0]
    pair = frozenset((left, right))
    assert len(pair) == 2
    assert cache._digest(pair) == cache._digest(frozenset((right, left)))
    assert cache._digest(pair) != cache._digest(frozenset((left,)))


def test_primitive_subclasses_are_not_compiler_constants():
    class Substring(str):
        pass

    with pytest.raises(ValueError, match='uncacheable constant'):
        cache._digest(Substring('not an exact string'))


def test_legacy_digest_entry_is_a_miss(monkeypatch):
    source = b'x=1'
    key = cache.compiler_key(source, '/legacy.py')
    old_key = [*key[:-1], 'exec:flags=0:dont_inherit:digest-v2']
    monkeypatch.setattr(cache, 'read', lambda candidate: ['0' * 64] if candidate == old_key else None)
    assert cache.expected_digests(source, '/legacy.py') is None
