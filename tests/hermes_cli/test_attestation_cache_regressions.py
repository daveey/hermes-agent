"""Review regressions: typed constants and descriptor trust at the reader boundary."""
import json
import os
from types import SimpleNamespace

import pytest

from hermes_cli import code_attestation_cache as cache
from tests.hermes_cli.test_code_attestation import run_probe


def test_seed_cache_hit_rejects_changed_function_code(tmp_path):
    result = run_probe(tmp_path, r'''
        from hermes_cli import code_attestation_cache as cache, local_work
        def derived(source, filename):
            code = compile(source, filename, 'exec', flags=0, dont_inherit=True)
            return [cache.code_digest(c) for c in cache.codes(code)]
        cache.expected_digests = derived
        local_work.Registry.reserve.__code__ = local_work.Registry.reserve.__code__.replace(co_name='skewed')
        other = Attestation(root, subprocess_sha)
        print(json.dumps(other.unknowns()))
    ''')
    assert 'seed-code-skew:hermes_cli.local_work' in result


def test_stdlib_cache_hit_does_not_accept_wrong_digest(tmp_path):
    result = run_probe(tmp_path, r'''
        import collections
        from hermes_cli import code_attestation_cache as cache
        filename = collections.__file__
        source = pathlib.Path(filename).read_bytes()
        expected = compile(source, filename, 'exec', flags=0, dont_inherit=True)
        cache.read = lambda key: [cache.code_digest(expected)]
        good = a._interpreter_code(expected, module=True)
        bad = a._interpreter_code(compile('counterfeit=1', filename, 'exec'), module=True)
        print(json.dumps({'good': good, 'bad': bad}))
    ''')
    assert result == {'good': True, 'bad': False}


def test_slice_constants_prewarm_all_optimization_levels(tmp_path, monkeypatch):
    path = tmp_path / 'slice.py'
    path.write_text('def f(x):\n    return x[1:2], x[:], x[::2]\n')
    published = []
    monkeypatch.setattr(cache, 'publish', lambda key, value: published.append((key, value)))
    assert cache.prewarm(tmp_path) == 3
    assert len(published) == 3
    assert cache._digest(slice(1, 2, None)) != cache._digest((1, 2, None))
    assert cache._digest(slice(1, 2, None)) != cache._digest(slice(1, 3, None))


def test_code_and_lookalike_tuple_are_distinct():
    module = compile('def f():\n    return 1\n', '/a.py', 'exec', flags=0, dont_inherit=True)
    f = module.co_consts[0]
    lookalike = ('code', f.co_argcount, f.co_posonlyargcount, f.co_kwonlyargcount, f.co_nlocals,
                 f.co_stacksize, f.co_flags, f.co_code, f.co_consts, f.co_names, f.co_varnames,
                 f.co_filename, f.co_name, f.co_qualname, f.co_firstlineno, f.co_linetable,
                 f.co_exceptiontable, f.co_freevars, f.co_cellvars)
    forged = module.replace(co_consts=(lookalike,) + module.co_consts[1:])
    assert forged != module
    assert cache.code_digest(forged) != cache.code_digest(module)


@pytest.fixture
def readable_entry(tmp_path, monkeypatch):
    root = tmp_path / 'cache'
    root.mkdir()
    key = ['test']
    path = root / cache._name(key)
    path.write_text(json.dumps({'key': key, 'value': ['valid']}))
    path.chmod(0o644)
    monkeypatch.setattr(cache, 'CACHE_ROOT', root)
    # Only ownership is synthetic: actual descriptor traversal and mode tests remain.
    monkeypatch.setattr(cache, '_trusted', lambda st, directory=False: not st.st_mode & 0o022 or directory)
    assert cache.read(key) == ['valid']
    return root, path, key


def test_ancestor_trust_checked_after_open(readable_entry, monkeypatch):
    root, _path, key = readable_entry
    real = cache._trusted
    inode = root.stat().st_ino
    monkeypatch.setattr(cache, '_trusted', lambda st, directory=False: st.st_ino != inode and real(st, directory))
    assert cache.read(key) is None


def test_file_trust_checked_after_open(readable_entry):
    _root, path, key = readable_entry
    path.chmod(0o666)
    assert cache.read(key) is None


def test_hardlinked_entry_is_a_miss(readable_entry):
    root, path, key = readable_entry
    os.link(path, root / 'alias')
    assert cache.read(key) is None


def test_final_symlink_even_to_valid_payload_is_a_miss(readable_entry):
    root, path, key = readable_entry
    target = root / 'valid-target'
    path.rename(target)
    path.symlink_to(target)
    assert cache.read(key) is None


@pytest.mark.parametrize('field', ['st_size', 'st_mtime_ns', 'st_ctime_ns'])
def test_descriptor_changed_during_read_is_a_miss(readable_entry, monkeypatch, field):
    _root, path, key = readable_entry
    real = os.fstat
    inode = path.stat().st_ino
    calls = []
    def changed(fd):
        st = real(fd)
        if st.st_ino != inode:
            return st
        calls.append(1)
        if len(calls) == 1:
            return st
        fields = {name: getattr(st, name) for name in dir(st) if name.startswith('st_')}
        fields[field] += 1
        return SimpleNamespace(**fields)
    monkeypatch.setattr(cache.os, 'fstat', changed)
    assert cache.read(key) is None
    assert len(calls) == 2


def test_module_cannot_match_only_a_nested_digest(monkeypatch):
    source = b'x=1'
    code = compile(source, '/a.py', 'exec')
    monkeypatch.setattr(cache, 'read', lambda key: ['0' * 64, cache.code_digest(code)])
    assert cache.matches(source, code) is False
    assert cache.matches(source, code, nested=True) is True


@pytest.mark.parametrize('relative', ['/absolute.py', '../escape.py', 'pkg/../escape.py', r'pkg\..\escape.py'])
def test_record_cached_paths_are_validated(monkeypatch, relative):
    monkeypatch.setattr(cache, 'read', lambda key: [[relative, 'a' * 64, 4]])
    assert cache.record_rows(b'') == []
