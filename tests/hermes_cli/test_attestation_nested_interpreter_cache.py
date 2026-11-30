"""Nested interpreter (generator-origin) checks use the protected cache; misses recompile."""
from pathlib import Path

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_cache as cache

SOURCE = b'def outer():\n    def inner():\n        return 1\n    return inner\n'


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / 'stdlib_mod.py'
    path.write_bytes(SOURCE)
    obj = object.__new__(ca.Attestation)
    monkeypatch.setattr(obj, '_trusted_stdlib', lambda filename: True, raising=False)
    module = compile(SOURCE, str(path), 'exec', flags=0, dont_inherit=True)
    outer = next(c for c in module.co_consts if hasattr(c, 'co_code'))
    inner = next(c for c in outer.co_consts if hasattr(c, 'co_code'))
    return obj, path, module, outer, inner


def entry(path):
    module = compile(SOURCE, str(path), 'exec', flags=0, dont_inherit=True)
    return [cache.code_digest(c) for c in ca._codes(module)]


def test_nested_hit_skips_compiler(ledger, monkeypatch):
    obj, path, module, outer, inner = ledger
    monkeypatch.setattr(cache, 'read', lambda key: entry(path))
    monkeypatch.setattr(obj, '_compiled', lambda *a: pytest.fail('cache hit compiled'))
    assert obj._interpreter_code(inner)
    assert obj._interpreter_code(outer)
    assert obj._interpreter_code(module, module=True)


@pytest.mark.parametrize('nested_index', [3, 4], ids=['outer', 'inner'])
def test_module_query_rejects_nested_only_digest(ledger, monkeypatch, nested_index):
    obj, path, *_ = ledger
    nested = ledger[nested_index]
    monkeypatch.setattr(cache, 'read', lambda key: entry(path))
    monkeypatch.setattr(obj, '_compiled', lambda *a: pytest.fail('module cache answer compiled'))
    assert obj._interpreter_code(nested, module=True) is False


def test_nested_forgeries_are_never_accepted_from_cache(ledger, monkeypatch):
    obj, path, _module, _outer, inner = ledger
    monkeypatch.setattr(cache, 'read', lambda key: entry(path))
    real = compile(SOURCE, str(path), 'exec', flags=0, dont_inherit=True)
    monkeypatch.setattr(obj, '_compiled', lambda *a: real)
    other = path.with_name('other.py')
    other.write_bytes(SOURCE)
    assert not obj._interpreter_code(inner.replace(co_filename=str(other)))
    assert not obj._interpreter_code(inner.replace(co_code=inner.co_code + b'\x00\x00'))
    assert not obj._interpreter_code(inner.replace(co_consts=(None, 99)))


@pytest.mark.parametrize('value', [None, [], ['bad'], {}])
def test_miss_or_malformed_entry_uses_compiler(ledger, monkeypatch, value):
    obj, path, _module, _outer, inner = ledger
    calls = []
    real = compile(SOURCE, str(path), 'exec', flags=0, dont_inherit=True)
    monkeypatch.setattr(cache, 'read', lambda key: value)
    monkeypatch.setattr(obj, '_compiled', lambda *a: calls.append(a) or real)
    assert obj._interpreter_code(inner)
    assert len(calls) == 1


def test_cache_negative_answer_falls_back_to_compiler_and_still_decides(ledger, monkeypatch):
    obj, path, _module, _outer, inner = ledger
    # Entry exists but lists digests for different source: never trusted, compiler decides.
    other = compile(b'x = 1\n', str(path), 'exec', flags=0, dont_inherit=True)
    monkeypatch.setattr(cache, 'read', lambda key: [cache.code_digest(other)])
    calls = []
    real = compile(SOURCE, str(path), 'exec', flags=0, dont_inherit=True)
    monkeypatch.setattr(obj, '_compiled', lambda *a: calls.append(a) or real)
    assert obj._interpreter_code(inner)
    assert calls
    assert not obj._interpreter_code(inner.replace(co_consts=(None, 5)))


def test_source_change_changes_key(ledger):
    _, path, *_ = ledger
    assert cache.compiler_key(SOURCE, str(path)) != cache.compiler_key(SOURCE + b'#', str(path))
    assert isinstance(path, Path)
