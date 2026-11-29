"""Persistent-cache proofs; trust-policy seams are explicit in non-root fixtures."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_cache as cache
from tests.hermes_cli.test_code_attestation import run_probe


def entry(source, filename):
    code = compile(source, filename, 'exec', flags=0, dont_inherit=True)
    return [cache.code_digest(c) for c in ca._codes(code)]


def test_hit_skips_compiler_and_tampered_code_fails_closed(monkeypatch):
    source = b'value = 42\ndef work():\n    return "ok"\n'
    filename = '/reviewed/module.py'
    expected = entry(source, filename)
    monkeypatch.setattr(cache, 'read', lambda key: expected)
    ledger = object.__new__(ca.Attestation)
    monkeypatch.setattr(ledger, '_module_compilation', lambda *a: pytest.fail('cache hit compiled'))
    actual = compile(source, filename, 'exec', flags=0, dont_inherit=True)
    assert ledger._module_matches(source, actual)
    assert not ledger._module_matches(source, compile('value = 99', filename, 'exec'))
    assert not ledger._module_matches(source, actual.replace(co_filename='/elsewhere.py'))
    nested = actual.co_consts[1]
    assert cache.matches(source, nested, nested=True)
    assert not cache.matches(source, nested.replace(co_filename='/nested-forgery.py'), nested=True)


def test_missing_and_malformed_entries_use_existing_compiler(monkeypatch):
    source = b'x=1'
    code = compile(source, '/a.py', 'exec')
    ledger = object.__new__(ca.Attestation)
    calls = []
    monkeypatch.setattr(ledger, '_module_compilation', lambda *a: calls.append(a) or code)
    for value in (None, {}, [], ['not-a-digest']):
        monkeypatch.setattr(cache, 'read', lambda key: value)
        assert ledger._module_matches(source, code)
    assert len(calls) == 4


def test_cache_key_binds_source_filename_optimization_and_python():
    key = cache.compiler_key(b'x=1', '/a.py')
    assert key != cache.compiler_key(b'x=2', '/a.py')
    assert key != cache.compiler_key(b'x=1', '/b.py')
    assert key != cache.compiler_key(b'x=1', '/a.py', 2 if sys.flags.optimize != 2 else 0)
    assert sys.version in key
    assert ca._blob(b'x=1') in key


@pytest.mark.parametrize('field,value', [
    ('co_code', b'd\x00S\x00'), ('co_consts', (None, 2)), ('co_name', 'changed'),
    ('co_qualname', 'changed'), ('co_flags', 1), ('co_firstlineno', 40),
    ('co_linetable', b''), ('co_exceptiontable', b'x'), ('co_filename', '/b.py'),
    ('co_names', ('changed',)), ('co_stacksize', 20),
])
def test_digest_covers_code_fields(field, value):
    code = compile('x=1', '/a.py', 'exec')
    assert cache.code_digest(code) != cache.code_digest(code.replace(**{field: value}))


def test_digest_stable_across_hash_seeds_and_reference_sharing(tmp_path):
    script = tmp_path / 'digest.py'
    script.write_text('import sys; sys.path.insert(0, sys.argv[1]); '
                      'from hermes_cli.code_attestation_cache import code_digest; '
                      'print(code_digest(compile("x={1, 2, 3, \'a\', \'b\'}", "/x.py", "exec")))')
    values = [subprocess.check_output([sys.executable, '-I', str(script), str(Path(ca.__file__).parents[1])],
              env={**os.environ, 'PYTHONHASHSEED': seed}, text=True).strip() for seed in ('1', '2', 'random')]
    assert len(set(values)) == 1
    code = compile('x=("same", "same")', '/x.py', 'exec')
    assert cache.code_digest(code) == cache.code_digest(code.replace())


def test_root_policy_rejects_writable_or_foreign_owned_files(tmp_path):
    path = tmp_path / 'file'
    path.write_text('{}')
    st = path.stat()
    # Genuine filesystem owner/mode check, not a cached read stub.
    assert cache._trusted(st) == (os.getuid() == 0)
    path.chmod(0o666)
    assert not cache._trusted(path.stat())
    assert not cache._trusted(tmp_path.stat())


def test_descriptor_reader_refuses_untrusted_parent_symlinks_and_bad_json(tmp_path, monkeypatch):
    root = tmp_path / 'cache'
    root.mkdir()
    monkeypatch.setattr(cache, 'CACHE_ROOT', root)
    key = ['test']
    path = root / cache._name(key)
    path.write_text(json.dumps({'key': key, 'value': ['hello']}))
    path.chmod(0o644)
    assert cache.read(key) is None  # user-owned or /tmp-style writable ancestor
    # Synthetic trust seam isolates fd traversal/payload handling from root ownership.

    # pytest's parent may be sticky-writable; allow those dirs only in this seam.
    monkeypatch.setattr(cache, '_trusted', lambda st, directory=False: directory or not st.st_mode & 0o022)
    assert cache.read(key) == ['hello']
    path.write_text('{')
    assert cache.read(key) is None
    path.unlink()
    target = root / 'target'
    target.write_text(json.dumps({'key': key, 'value': ['forged']}))
    path.symlink_to(target)
    assert cache.read(key) is None
    path.unlink()
    path.write_text(json.dumps({'key': ['wrong'], 'value': ['forged']}))
    path.chmod(0o644)
    assert cache.read(key) is None
    path.chmod(0o666)
    assert cache.read(key) is None


def test_record_cache_preserves_duplicates_and_drops_unsafe_rows(monkeypatch, tmp_path):
    digest = 'a' * 64
    import base64
    encoded = base64.urlsafe_b64encode(bytes.fromhex(digest)).decode().rstrip('=')
    record = (f'pkg/a.py,sha256={encoded},4\npkg/a.py,sha256={encoded},4\n'
              f'../escape,sha256={encoded},4\n/absolute,sha256={encoded},4\n'
              'nohash,,4\nbad,sha256=aa,NaN\n').encode()
    rows = cache.parse_record(record)
    assert rows == [['pkg/a.py', digest, 4]] * 2
    seen = []
    monkeypatch.setattr(cache, 'read', lambda key: seen.append(key) or rows)
    monkeypatch.setattr(cache, 'parse_record', lambda data: pytest.fail('hit reparsed'))
    assert cache.record_rows(record) == rows
    assert seen == [['record', 1, hashlib.sha256(record).hexdigest()]]
    index = ca._DependencyIndex(tmp_path, [])
    index._parse(tmp_path, tmp_path / 'pkg-1.dist-info', record)
    assert tmp_path / 'pkg/a.py' in index._ambiguous


def test_real_audit_rejects_tampered_execution_with_digest_cache_present(tmp_path):
    result = run_probe(tmp_path, r'''
        from hermes_cli import code_attestation_cache as cache
        p = pathlib.Path('plugin'); p.mkdir()
        f = (p / 'entry.py').resolve(); source = b'value = 42\n'; f.write_bytes(source)
        expected = compile(source, str(f), 'exec', flags=0, dont_inherit=True)
        # Trusted-reader seam; real audit hook, executed code, and ledger refusal.
        cache.read = lambda key: [cache.code_digest(expected)]
        a.register_component_root('reviewed', p, 'plugin', digests={'entry.py': hashlib.sha256(source).hexdigest()})
        exec(expected, {})
        exec(compile('value = 99', str(f), 'exec'), {})
        print(json.dumps({'units': a.executed_units(), 'unknowns': a.unknowns()}))
    ''')
    assert len(result['units']) == 1
    assert any('executed-code-mismatch:' in reason for reason in result['unknowns'])


def test_publisher_requires_root_before_creating_anything(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'CACHE_ROOT', tmp_path / 'absent' / 'v1')
    monkeypatch.setattr(cache.os, 'geteuid', lambda: 1000)
    with pytest.raises(PermissionError):
        cache.publish(['test'], [])
    assert not cache.CACHE_ROOT.exists()


def test_prewarm_compiles_without_executing_and_caches_record_bytes(tmp_path, monkeypatch):
    root = tmp_path / 'core'
    root.mkdir()
    source = b'raise RuntimeError("must never execute during prewarm")\n'
    path = root / 'module.py'
    path.write_bytes(source)
    (root / 'bad.py').write_text('invalid source !')
    excluded = root / 'node_modules'
    excluded.mkdir()
    (excluded / 'ignored.py').write_text('x=1')
    site = tmp_path / 'site-packages'
    info = site / 'pkg-1.dist-info'
    info.mkdir(parents=True)
    record = b'pkg.py,,1\n'
    (info / 'RECORD').write_bytes(record)
    published = []
    monkeypatch.setattr(cache, 'publish', lambda key, value: published.append((key, value)))
    assert cache.prewarm(root, [site]) == 3
    for optimize in (0, 1, 2):
        key, digests = published[optimize]
        assert key == cache.compiler_key(source, str(path), optimize)
        assert digests == [cache.code_digest(compile(source, str(path), 'exec',
                           flags=0, dont_inherit=True, optimize=optimize))]
    assert published[-1] == (['record', 1, hashlib.sha256(record).hexdigest()], [])
