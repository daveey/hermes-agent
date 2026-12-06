"""Cutover custody must fail closed before identity and remote publication."""
import os
import stat

import pytest

from hermes_cli import direct_cutover as cutover


@pytest.mark.parametrize('option,alias', [('--home', '--hom'), ('--home', '--ho'),
                                         ('--root-home', '--root-h'), ('--evidence', '--ev')])
def test_abbreviated_duplicate_refuses_before_client(tmp_path, monkeypatch, option, alias):
    home = tmp_path / 'home'
    home.mkdir()
    calls = []
    monkeypatch.setattr(cutover, 'configured_client', lambda *_: calls.append('client'))
    args = ['initialize', '--home', str(home), '--root-home', str(home),
            '--evidence', str(tmp_path / 'evidence'), alias, str(home)]
    assert option in args
    with pytest.raises(SystemExit) as exc:
        cutover.main(args)
    assert exc.value.code == 2
    assert calls == [] and list(home.iterdir()) == []


def test_nested_evidence_entries_durable_before_identity(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    (home / 'state.db').write_bytes(b'original')
    evidence_root = tmp_path / 'separate-evidence-root'
    evidence_root.mkdir()
    evidence = evidence_root / 'new-parent' / 'new-child' / 'backup'
    synced = []
    fsync = os.fsync

    def track(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            info = os.fstat(fd)
            synced.append((info.st_dev, info.st_ino))
        fsync(fd)

    monkeypatch.setattr(cutover.os, 'fsync', track)
    cutover.retain_backup(home, home, evidence)
    # Every edge, including existing parent -> newly created child, is durable.
    for directory in (evidence, evidence.parent, evidence.parent.parent, evidence_root):
        info = directory.stat()
        assert (info.st_dev, info.st_ino) in synced
    assert not (home / 'install_id').exists()


@pytest.mark.parametrize('replay', [False, True])
@pytest.mark.parametrize('failed_path', ['evidence', 'home'])
def test_directory_sync_failure_prevents_network(tmp_path, monkeypatch, replay, failed_path):
    home = tmp_path / 'home'
    home.mkdir()
    (home / 'state.db').write_bytes(b'original')
    evidence = tmp_path / 'evidence'

    class Client:
        calls = []

        def request(self, *args, **kwargs):
            self.calls.append(args)
            raise RuntimeError('unexpected network')

    client = Client()
    if replay:
        # A retained receipt does not turn an unconfirmed durable path into authority.
        class Offline(Client):
            def request(self, *args, **kwargs):
                raise OSError('offline')
        with pytest.raises(OSError, match='offline'):
            cutover.initialize(Offline(), home=str(home), root_home=str(home), evidence=str(evidence))
    fsync = os.fsync

    def fail_directory(fd):
        info = os.fstat(fd)
        expected = (tmp_path / failed_path).stat()
        if (stat.S_ISDIR(os.fstat(fd).st_mode)
                and (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino)):
            raise OSError('directory sync refused')
        fsync(fd)

    monkeypatch.setattr(cutover.os, 'fsync', fail_directory)
    with pytest.raises(OSError, match='directory sync refused'):
        cutover.initialize(client, home=str(home), root_home=str(home), evidence=str(evidence))
    assert client.calls == []
    if not replay and failed_path == 'evidence':
        assert not (home / 'install_id').exists()
