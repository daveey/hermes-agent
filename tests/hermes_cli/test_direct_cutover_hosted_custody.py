"""Hosted cutover custody uses raw bytes and explicit, verified retries only."""
from __future__ import annotations

import json
import os

import pytest

from hermes_cli import direct_cutover as cutover
from hermes_cli import direct_cutover_hosted_custody as hosted
from hermes_cli.control_plane import ControlPlaneError


class Client:
    def __init__(self):
        self.calls = []
        self.fail = False

    def request(self, method, path, *, body):
        self.calls.append((method, path, dict(body)))
        assert path == cutover.ENSURE
        if self.fail:
            raise ControlPlaneError('unknown ensure outcome')
        return dict(body, ready=True)


@pytest.fixture
def layout(tmp_path):
    root = tmp_path / 'root'
    home = root / 'profiles' / 'alpha'
    home.mkdir(parents=True)
    (root / 'install_id').write_text('a' * 32 + '\n')
    originals = {}
    for directory, names in (
        (home, ['state.db', 'aurora-coordination.db', 'aurora-coordination.db-wal',
                'aurora-coordination.db-shm']),
        (root, ['shared-state.db', 'shared-state.db-wal', 'shared-state.db-shm',
                'async-delegations.db', 'async-delegations.db-wal', 'async-delegations.db-shm']),
    ):
        for name in names:
            path = directory / name
            originals[path] = b'not a SQLite database\x00\xff' + name.encode()
            path.write_bytes(originals[path])
        tree = directory / 'hosted-room-attachments'
        (tree / 'empty').mkdir(parents=True)
        (tree / 'blobs').mkdir()
        for name in ['one', 'two']:
            path = tree / 'blobs' / name
            originals[path] = b'raw attachment\x00\xff' + str(directory).encode() + name.encode()
            path.write_bytes(originals[path])
    return home, root, tmp_path / 'evidence', Client(), originals


def initialize(layout):
    home, root, evidence, client, _ = layout
    return cutover.initialize(client, home=str(home), root_home=str(root),
                              evidence=str(evidence), allocate_epoch=False)


def frozen(layout):
    home, _, evidence, _, _ = layout
    return {str(path): path.read_bytes() for directory in (home, evidence)
            for path in directory.rglob('*') if path.is_file()}


def test_raw_database_and_both_placement_attachment_bytes_retained(layout):
    home, root, evidence, client, originals = layout
    assert initialize(layout)['ready']
    for source, raw in originals.items():
        assert source.read_bytes() == raw
        if source.name == 'state.db':
            copy = evidence / source.name
        else:
            label, parent = ('target', home) if source.is_relative_to(home) else ('root', root)
            copy = evidence / 'hosted-v1' / label / source.relative_to(parent)
        assert copy.read_bytes() == raw
    for label in ('target', 'root'):
        assert (evidence / 'hosted-v1' / label / 'hosted-room-attachments' / 'empty').is_dir()
    snapshot = frozen(layout)
    assert initialize(layout)['ready']
    assert frozen(layout) == snapshot
    assert len(client.calls) == 2


def test_old_receipt_upgrade_preserves_original_bytes(layout, monkeypatch):
    home, _, evidence, client, _ = layout
    retain = hosted.retain_or_verify
    monkeypatch.setattr(hosted, 'retain_or_verify', lambda *_: None)
    initialize(layout)
    old = {path: path.read_bytes() for path in (home / '.direct-cutover.json', evidence / 'manifest.json')}
    monkeypatch.setattr(hosted, 'retain_or_verify', retain)
    initialize(layout)
    assert (home / hosted.RECEIPT).exists()
    assert all(path.read_bytes() == raw for path, raw in old.items())
    assert len(client.calls) == 2


@pytest.mark.parametrize('kind', ['database', 'attachment', 'manifest', 'receipt', 'extra', 'missing'])
def test_tamper_refuses_before_network(layout, kind):
    home, _, evidence, client, _ = layout
    initialize(layout)
    backup = evidence / 'hosted-v1'
    def change_receipt():
        path = home / hosted.RECEIPT
        value = json.loads(path.read_text())
        value['install_id'] = 'b' * 32
        path.write_text(json.dumps(value))
    actions = {
        'database': lambda: (backup / 'root/shared-state.db').write_bytes(b'changed'),
        'attachment': lambda: (backup / 'target/hosted-room-attachments/blobs/one').write_bytes(b'changed'),
        'manifest': lambda: (backup / 'manifest.json').write_text('{}'),
        'receipt': change_receipt,
        'extra': lambda: (backup / 'injected').write_text('extra'),
        'missing': lambda: (backup / 'root/async-delegations.db').unlink(),
    }
    actions[kind]()
    calls = list(client.calls)
    with pytest.raises((ValueError, OSError)):
        initialize(layout)
    assert client.calls == calls


def test_unknown_ensure_explicit_retry_no_local_mutation(layout):
    home, _, evidence, client, _ = layout
    client.fail = True
    with pytest.raises(ControlPlaneError, match='unknown'):
        initialize(layout)
    assert len(client.calls) == 1
    assert (home / hosted.RECEIPT).exists() and (evidence / 'hosted-v1').exists()
    snapshot = frozen(layout)
    client.fail = False
    initialize(layout)
    assert len(client.calls) == 2 and client.calls[0] == client.calls[1]
    assert frozen(layout) == snapshot


@pytest.mark.parametrize('stage', ['copy', 'directory'])
def test_strict_fsync_failure_retains_evidence_and_never_calls_network(layout, monkeypatch, stage):
    _, _, evidence, client, _ = layout
    original = cutover.sync_custody_path

    def sync(path):
        if path == evidence / 'hosted-v1':
            raise OSError('strict directory fsync failed')
        return original(path)

    original_fsync = os.fsync

    def fsync(fd):
        # Linux-only test runner: resolve fd to target rather than count unrelated fsyncs.
        target = os.readlink(f'/proc/self/fd/{fd}')
        if '/hosted-v1/' in target and target.endswith('aurora-coordination.db'):
            raise OSError('strict copy fsync failed')
        return original_fsync(fd)

    if stage == 'directory':
        monkeypatch.setattr(cutover, 'sync_custody_path', sync)
    else:
        monkeypatch.setattr(hosted.os, 'fsync', fsync)
    with pytest.raises(OSError, match='strict'):
        initialize(layout)
    assert client.calls == [] and (evidence / 'hosted-v1').exists()
    assert not (layout[0] / hosted.RECEIPT).exists()
    monkeypatch.undo()
    with pytest.raises(FileExistsError):
        initialize(layout)
    assert client.calls == []


@pytest.mark.parametrize('kind', ['db-link', 'tree-link', 'nested-link', 'fifo'])
def test_source_symlinks_special_files_refused(layout, tmp_path, kind):
    home, _, _, client, _ = layout
    if kind == 'db-link':
        path = home / 'aurora-coordination.db'
        path.unlink()
        path.symlink_to(home / 'state.db')
    elif kind == 'tree-link':
        (home / 'hosted-room-attachments/escape').symlink_to(tmp_path, target_is_directory=True)
    elif kind == 'nested-link':
        (home / 'hosted-room-attachments/blobs/escape').symlink_to(home / 'state.db')
    else:
        os.mkfifo(home / 'aurora-coordination.db-extra')
    with pytest.raises(ValueError):
        initialize(layout)
    assert client.calls == []


def test_inventory_change_during_copy_refused(layout, monkeypatch):
    home, _, evidence, client, _ = layout
    original = hosted.shutil.copyfileobj

    def copy(source, destination):
        original(source, destination)
        if '/hosted-v1/' in str(destination.name):
            (home / 'aurora-coordination.db-new').write_bytes(b'new sidecar')

    monkeypatch.setattr(hosted.shutil, 'copyfileobj', copy)
    with pytest.raises(ValueError, match='changed during backup'):
        initialize(layout)
    assert client.calls == [] and (evidence / 'hosted-v1').exists()
    assert not (home / hosted.RECEIPT).exists()


@pytest.mark.parametrize('kind', ['receipt-link', 'backup-link', 'parent-link'])
def test_replay_symlinks_refused(layout, kind):
    home, _, evidence, client, _ = layout
    initialize(layout)
    if kind == 'receipt-link':
        path = home / hosted.RECEIPT
    elif kind == 'backup-link':
        path = evidence / 'hosted-v1/root/shared-state.db'
    else:
        path = evidence / 'hosted-v1/target/hosted-room-attachments/blobs'
    moved = path.with_name(path.name + '-moved')
    path.rename(moved)
    path.symlink_to(moved, target_is_directory=moved.is_dir())
    calls = list(client.calls)
    with pytest.raises(ValueError):
        initialize(layout)
    assert client.calls == calls


@pytest.mark.parametrize('name', ['../escape', '/escape', 'target/../../escape', 'target/unrelated',
                                 'root/shared-state.db/escape'])
def test_manifest_path_controls_even_with_matching_hash(layout, name):
    home, _, evidence, client, _ = layout
    initialize(layout)
    manifest_path = evidence / 'hosted-v1/manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['entries'][name] = {'kind': 'directory'}
    manifest_path.write_text(json.dumps(manifest))
    receipt_path = home / hosted.RECEIPT
    receipt = json.loads(receipt_path.read_text())
    receipt['manifest_sha256'] = cutover.digest(manifest_path)
    receipt_path.write_text(json.dumps(receipt))
    calls = list(client.calls)
    with pytest.raises(ValueError, match='filename'):
        initialize(layout)
    assert client.calls == calls


@pytest.mark.parametrize('mutation', ['bytes', 'stamp'])
def test_source_change_during_copy_refused(layout, monkeypatch, mutation):
    home, _, _, client, _ = layout
    original = hosted.shutil.copyfileobj

    def copy(source, destination):
        original(source, destination)
        if '/hosted-v1/' in str(destination.name):
            path = home / 'aurora-coordination.db'
            if mutation == 'bytes':
                path.write_bytes(b'concurrent write')
            else:
                info = path.stat()
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1))

    monkeypatch.setattr(hosted.shutil, 'copyfileobj', copy)
    with pytest.raises(ValueError, match='changed during backup|backup verification failed'):
        initialize(layout)
    assert client.calls == []


def test_replay_strict_directory_fsync_failure_refuses_network(layout, monkeypatch):
    _, _, evidence, client, _ = layout
    initialize(layout)
    calls = list(client.calls)
    original = cutover.sync_custody_path

    def sync(path):
        if path == evidence / 'hosted-v1':
            raise OSError('strict replay fsync failed')
        return original(path)

    monkeypatch.setattr(cutover, 'sync_custody_path', sync)
    with pytest.raises(OSError, match='strict replay'):
        initialize(layout)
    assert client.calls == calls


def test_unknown_ack_explicit_retry_unchanged_custody(layout, monkeypatch):
    client = layout[3]
    request = client.request

    def unknown(*args, **kwargs):
        request(*args, **kwargs)
        return {'ready': True}

    monkeypatch.setattr(client, 'request', unknown)
    with pytest.raises(ValueError, match='Unknown initializer acknowledgement'):
        initialize(layout)
    assert len(client.calls) == 1
    snapshot = frozen(layout)
    monkeypatch.setattr(client, 'request', request)
    initialize(layout)
    assert frozen(layout) == snapshot
    assert len(client.calls) == 2


@pytest.mark.parametrize('location', ['target', 'root'])
@pytest.mark.parametrize('failed_pass', [1, 2, 'persistent'])
def test_inventory_scan_error_refuses_before_network(layout, monkeypatch, location, failed_pass):
    home, root, evidence, client, originals = layout
    directory = home if location == 'target' else root
    original = os.scandir
    scans = 0

    def scandir(path):
        nonlocal scans
        if os.fspath(path) == str(directory):
            scans += 1
            if failed_pass == 'persistent' or scans == failed_pass:
                raise OSError('custody inventory scan failed')
        return original(path)

    # Inject at the actual filesystem enumeration boundary: glob used to swallow
    # these errors and could mistake both unavailable inventories for empty ones.
    monkeypatch.setattr(os, 'scandir', scandir)
    with pytest.raises(OSError, match='inventory scan failed'):
        initialize(layout)
    assert client.calls == []
    assert (evidence / hosted.SUBDIRECTORY).is_dir()
    assert not (home / hosted.RECEIPT).exists()
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    old_receipt = (home / '.direct-cutover.json').read_bytes()
    old_manifest = (evidence / 'manifest.json').read_bytes()
    monkeypatch.undo()
    with pytest.raises(FileExistsError):
        initialize(layout)
    assert client.calls == []
    assert (home / '.direct-cutover.json').read_bytes() == old_receipt
    assert (evidence / 'manifest.json').read_bytes() == old_manifest


def test_evidence_inside_attachments_refused(layout):
    home, root, _, client, originals = layout
    evidence = home / 'hosted-room-attachments/evidence'
    nested = home, root, evidence, client, originals
    with pytest.raises(ValueError, match='inside attachment'):
        initialize(nested)
    assert client.calls == []
