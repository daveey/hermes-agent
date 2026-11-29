"""Bounded fresh disk metadata, including real worktree and packed-ref layouts."""
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from hermes_cli import code_provenance_disk as disk


def test_head_loose_packed_detached_and_linked(tmp_path):
    common = tmp_path / 'common'
    common.mkdir()
    work = tmp_path / 'work'
    work.mkdir()
    git = tmp_path / 'git'
    git.mkdir()
    (work / '.git').write_text('gitdir: ../git')
    (git / 'commondir').write_text('../common')
    (git / 'HEAD').write_text('ref: refs/heads/topic')
    ref = common / 'refs/heads/topic'
    ref.parent.mkdir(parents=True)
    ref.write_text('a' * 40)
    assert disk.disk_identity(work, time.monotonic() + 2) == {'sha': 'a' * 40, 'error': None}
    ref.unlink()
    (common / 'packed-refs').write_text('# comment\n' + 'b' * 40 + ' refs/heads/other\n' +
                                      'c' * 40 + ' refs/heads/topic\n')
    assert disk.disk_identity(work, time.monotonic() + 2) == {'sha': 'c' * 40, 'error': None}
    (git / 'HEAD').write_text('d' * 40)
    assert disk.disk_identity(work, time.monotonic() + 2)['sha'] == 'd' * 40


@pytest.mark.parametrize('head', ['ref: ../outside', 'ref: /outside', 'ref: refs/../outside',
    'ref: refs\\outside', 'g' * 40, 'a' * 39, 'ref: refs/heads/absent'])
def test_malformed_and_missing_metadata_explicit_unavailable(tmp_path, head):
    git = tmp_path / '.git'
    git.mkdir()
    (git / 'HEAD').write_text(head)
    result = disk.disk_identity(tmp_path, time.monotonic() + 2)
    assert result['sha'] is None and result['error'] is not None


def test_no_git_and_bad_gitdir(tmp_path):
    assert disk.disk_identity(tmp_path, time.monotonic() + 2)['error'] == 'FileNotFoundError'
    (tmp_path / '.git').write_text('not a gitdir')
    assert disk.disk_identity(tmp_path, time.monotonic() + 2)['error'] == 'ValueError'


def test_bounds_head_line_and_packed_total(tmp_path, monkeypatch):
    git = tmp_path / '.git'
    git.mkdir()
    head = git / 'HEAD'
    head.write_text('a' * (disk.MAX_METADATA + 1))
    assert disk.disk_identity(tmp_path, time.monotonic() + 2)['error'] == 'ValueError'
    head.write_text('ref: refs/heads/topic')
    packed = git / 'packed-refs'
    packed.write_text('x' * (disk.MAX_METADATA + 1))
    assert disk.disk_identity(tmp_path, time.monotonic() + 2)['error'] == 'ValueError'
    packed.write_text('# comment\n' * 100)
    monkeypatch.setattr(disk, 'MAX_PACKED_REFS', 100)
    assert disk.disk_identity(tmp_path, time.monotonic() + 2)['error'] == 'ValueError'
    monkeypatch.setattr(disk, 'MAX_PACKED_REFS', 10000)
    assert disk.disk_identity(tmp_path, time.monotonic() + 2)['error'] == 'ValueError'
    assert disk.disk_identity(tmp_path, time.monotonic() - 1) == {'sha': None, 'error': 'TimeoutError'}


@pytest.mark.parametrize('ref', ['outside', 'refs/../outside', r'refs/heads\other'])
def test_invalid_ref_cannot_read_an_existing_valid_sha(tmp_path, ref):
    git = tmp_path / '.git'
    git.mkdir()
    (git / 'refs').mkdir()
    (git / 'HEAD').write_text('ref: ' + ref)
    (git / ref).parent.mkdir(parents=True, exist_ok=True)
    (git / ref).write_text('a' * 40)
    with pytest.raises(ValueError, match='git_ref_invalid'):
        disk._head(tmp_path, time.monotonic() + 2)


def test_metadata_read_checks_size_and_post_syscall_deadline(tmp_path, monkeypatch):
    path = tmp_path / 'HEAD'
    path.write_bytes(b'a' * (disk.MAX_METADATA + 1))
    with pytest.raises(ValueError, match='git_metadata_too_large'):
        disk._read(path, time.monotonic() + 2)
    path.write_text('a' * 40)
    ticks = iter((0, 10))
    monkeypatch.setattr(disk.time, 'monotonic', lambda: next(ticks))
    with pytest.raises(TimeoutError, match='disk_identity_deadline'):
        disk._read(path, 5)


@pytest.mark.parametrize('mode', ['line', 'total', 'parts'])
def test_packed_ref_guards_without_generic_error_mask(tmp_path, monkeypatch, mode):
    git = tmp_path / '.git'
    git.mkdir()
    (git / 'HEAD').write_text('ref: refs/heads/topic')
    packed = git / 'packed-refs'
    valid = 'a' * 40 + ' refs/heads/topic\n'
    if mode == 'line':
        # Oversize line still has a valid matching ref; bypass cannot hide in SHA validation.
        packed.write_text('x' * (disk.MAX_METADATA + 1) + ' refs/heads/topic\n')
        with pytest.raises(ValueError, match='git_metadata_too_large'):
            disk._head(tmp_path, time.monotonic() + 2)
    elif mode == 'total':
        packed.write_text('# comment\n' * 20 + valid)
        monkeypatch.setattr(disk, 'MAX_PACKED_REFS', 150)
        with pytest.raises(ValueError, match='git_metadata_too_large'):
            disk._head(tmp_path, time.monotonic() + 2)
    else:
        packed.write_text('#comment\n' + valid)
        assert disk._head(tmp_path, time.monotonic() + 2) == 'a' * 40


@pytest.mark.parametrize('mode', ['healthy', 'cold', 'warm'])
@pytest.mark.parametrize('entry', ['public', 'direct'])
@pytest.mark.parametrize('bom', [False, True])
def test_snapshot_disk_decode_never_dispatches_opaque_codec(tmp_path, mode, entry, bom):
    # -S is essential: site startup can warm utf_8_sig. Never clear codec caches
    # to manufacture coldness. Only unrelated normal file classification is stubbed.
    result = subprocess.run(
        [sys.executable, '-I', '-S', '-c', textwrap.dedent(r'''
            import sys, threading, time, encodings
            from pathlib import Path
            from types import SimpleNamespace
            sys.path.insert(0, sys.argv[1])
            from hermes_cli import code_attestation as ca
            from hermes_cli import code_inventory_diagnostics as ordinary
            from hermes_cli import code_attestation_inventory as inventory
            from hermes_cli.code_attestation_snapshot import snapshot
            root, mode, entry, bom = Path(sys.argv[2]), *sys.argv[3:]
            (root / '.git').mkdir()
            (root / '.git' / 'HEAD').write_bytes(
                (b'\xef\xbb\xbf' if bom == 'True' else b'') + b'a' * 40 + b'\n')
            a = object.__new__(ca.Attestation)
            a._lock = threading.RLock()
            a.core_root, a.boot_sha, a.route, a.stub_head_digest = root, 'a' * 40, None, None
            a._modules, a._components, a._blobs = {}, {}, {}
            a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
            a._generation = 0
            a._deps = SimpleNamespace(roots=(), dists={}, limit=False)
            a._units, a._native_loads, a._seed = [], [], []
            a._dep_units, a._unknown_sources, a._unknown_detail, a._generators = {}, {}, {}, {}
            a._launcher = None
            a.interpreter_identity = {}
            a._module_file = lambda *args: None
            ordinary.initialize_opaque_state(a)
            ordinary._inventory_helper = inventory
            ca._installed = a
            assert 'utf_8_sig' not in encodings._cache
            assert 'encodings.utf_8_sig' not in sys.modules
            if mode == 'warm':
                assert b'hello'.decode('utf-8-sig') == 'hello'
            calls = []
            class Opaque:
                def __getattribute__(self, name):
                    calls.append(name)
                    raise AssertionError('opaque codec callback: ' + name)
            name = 'encodings.utf_8_sig'
            # CPython 3.11/3.12 expose typing.io and typing.re as nonmodule
            # bindings. Keep them observable: expected raw history is the exact
            # preexisting opaque cut plus our injected codec, not a guessed zero.
            expected_names = {key for key, value in sys.modules.copy().items()
                              if value is not None and not issubclass(type(value), type(sys))}
            saved = sys.modules.get(name)
            if mode != 'healthy':
                sys.modules[name] = Opaque()
                expected_names.add(name)
            result = failure = None
            try:
                if entry == 'public':
                    result = ca.diagnostic_snapshot(deadline=time.monotonic() + 2)
                else:
                    result = snapshot(a, deadline=time.monotonic() + 2)
            except BaseException as exc:
                failure = exc
            finally:
                if saved is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = saved
            assert calls == [], calls
            assert failure is None, failure
            assert result.disk == {'sha': 'a' * 40, 'error': None}, result.disk
            assert a._opaque_state == 0
            assert result.inventory.retained_opaque_bindings == len(expected_names)
            assert {row[2] for row in a._opaque_modules.values()} == expected_names
            expected_reasons = {'opaque-module:' + str(i)
                                for i in range(1, len(expected_names) + 1)}
            assert set(a.latched_unknowns()) == expected_reasons
            assert a._blocking_unknowns == expected_reasons
            assert not a._extension_unknowns
            if expected_names:
                try:
                    a.integrity_observation()
                except ValueError as exc:
                    assert str(exc) == 'opaque_module_unattested', exc
                else:
                    raise AssertionError('removed opaque binding became trusted')
            print('codec snapshot controls passed', mode, entry, bom)
        '''), str(Path(__file__).resolve().parents[2]), str(tmp_path), mode, entry, str(bom)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('data,expected', [
    (b'abc', 'abc'), (b'\xef\xbb\xbfabc', 'abc'),
    (b'\xef\xbb\xbf', ''), (b'', ''),
    (b'\xef\xbb\xbf\xef\xbb\xbfabc', '\ufeffabc'),
    (b' \xef\xbb\xbfabc ', '\ufeffabc'),
    ('\ufeff\u00e9\n'.encode('utf-8'), '\u00e9'),
])
def test_disk_metadata_preserves_single_leading_bom_semantics(tmp_path, data, expected):
    path = tmp_path / 'HEAD'
    path.write_bytes(data)
    assert disk._read(path, time.monotonic() + 2) == expected


@pytest.mark.parametrize('data', [b'\xef', b'\xef\xbb', b'\xff', b'\xef\xbb\xbf\xff'])
def test_disk_metadata_invalid_utf8_remains_unavailable(tmp_path, data):
    git = tmp_path / '.git'
    git.mkdir()
    (git / 'HEAD').write_bytes(data)
    assert disk.disk_identity(tmp_path, time.monotonic() + 2) == {
        'sha': None, 'error': 'UnicodeDecodeError'}
