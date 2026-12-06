"""Retained install identity bytes need strict durability on every attempt."""
import os

import pytest

from hermes_cli import direct_cutover as cutover


@pytest.mark.parametrize('persistent_failure', [False, True])
def test_interrupted_identity_mint_retry_syncs_before_publication(tmp_path, monkeypatch, persistent_failure):
    home = tmp_path / 'home'
    home.mkdir()
    identity_path = home / 'install_id'
    real_fsync = os.fsync
    identity_syncs = []
    fail = True
    calls = []

    def sync(fd):
        info = os.fstat(fd)
        if identity_path.exists():
            expected = identity_path.stat()
            if (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
                identity_syncs.append(fail)
                if fail:
                    raise OSError('identity sync failed')
        real_fsync(fd)

    class Client:
        def request(self, method, path, *, body):
            calls.append(path)
            assert identity_syncs[-1] is False
            return {**body, 'ready': True}

    monkeypatch.setattr(cutover.os, 'fsync', sync)
    with pytest.raises(OSError, match='identity sync failed'):
        cutover.initialize(Client(), home=str(home), root_home=str(home),
                           evidence=str(tmp_path / 'first'), allocate_epoch=False)
    retained = identity_path.read_bytes()
    assert calls == []
    assert not (home / '.direct-cutover.json').exists()
    fail = persistent_failure
    kwargs = dict(home=str(home), root_home=str(home), evidence=str(tmp_path / 'retry'), allocate_epoch=False)
    if persistent_failure:
        with pytest.raises(OSError, match='identity sync failed'):
            cutover.initialize(Client(), **kwargs)
        assert calls == []
    else:
        assert cutover.initialize(Client(), **kwargs)['ready'] is True
        assert calls == [cutover.ENSURE]
        # Receipt replay must re-confirm the retained inode too.
        fail = True
        with pytest.raises(OSError, match='identity sync failed'):
            cutover.initialize(Client(), **kwargs)
        assert calls == [cutover.ENSURE]
    assert identity_path.read_bytes() == retained
    assert len(identity_syncs) >= 2
