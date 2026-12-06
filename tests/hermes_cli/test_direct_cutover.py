"""Explicit home preparation retains bytes and never rekeys or replays writes."""
from __future__ import annotations

import json

import pytest

from hermes_cli import direct_cutover as cutover
from hermes_cli.control_plane import ControlPlaneError


class Client:
    def __init__(self):
        self.calls = []
        self.body = None
        self.failure = False
        self.epoch = None
        self.instance = 'runtime'

    def request(self, method, path, *, body):
        self.calls.append((method, path, dict(body)))
        if path == cutover.ENSURE:
            self.body = dict(body)
            if self.failure:
                raise ControlPlaneError('unknown outcome')
            return dict(ready=True, **body)
        if path.endswith('/latest'):
            return dict(epoch=self.epoch, revision=0 if self.epoch is None else 1)
        if path.endswith('/epochs'):
            self.epoch = 1
            self.instance = body['instance_id']
            return dict(epoch=1, revision=1, instance_id=self.instance)
        return dict(ready=True, **body, epoch=1, instance_id=self.instance)


@pytest.fixture
def setup(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    (home / 'state.db').write_bytes(b'original sqlite bytes')
    (home / 'state.db-wal').write_bytes(b'retained wal')
    return home, tmp_path / 'evidence', Client()


def initialize(setup):
    home, evidence, client = setup
    return cutover.initialize(client, home=str(home), root_home=str(home), evidence=str(evidence))


def test_backup_before_identity_and_idempotent_exact_retry(setup, monkeypatch):
    home, evidence, client = setup
    original = cutover.retain_backup

    def checked(*args):
        assert not (home / 'install_id').exists()
        assert client.calls == []
        return original(*args)

    monkeypatch.setattr(cutover, 'retain_backup', checked)
    out = initialize(setup)
    identity = (home / 'install_id').read_bytes()
    assert out['ready'] is True and out['replayed'] is False
    assert len(identity) == 33
    for name in ('state.db', 'state.db-wal'):
        assert (evidence / name).read_bytes() == (home / name).read_bytes()
    manifest = json.loads((evidence / 'manifest.json').read_text())
    assert sorted(manifest['files']) == ['state.db', 'state.db-wal']
    assert initialize(setup)['replayed'] is True
    assert (home / 'install_id').read_bytes() == identity
    assert client.calls[0][2] == client.calls[4][2]
    assert not (home / 'aurora-coordination.db').exists()


@pytest.mark.parametrize('value', ['A'*32+'\n', 'bad', 'a'*32+' \n', '\ufeff'+'a'*32])
def test_existing_malformed_identity_never_regenerated(setup, value):
    home, evidence, client = setup
    (home / 'install_id').write_text(value)
    with pytest.raises(ValueError, match='Malformed'):
        initialize(setup)
    assert (home / 'install_id').read_text() == value
    assert not evidence.exists() and client.calls == []


def test_existing_identity_preserved_and_profile_mint_refused(setup):
    home, evidence, client = setup
    profile = home / 'profiles' / 'alpha'
    profile.mkdir(parents=True)
    with pytest.raises(ValueError, match='root home'):
        cutover.initialize(client, home=str(profile), root_home=str(home), evidence=str(evidence))
    assert not (home / 'install_id').exists() and not evidence.exists()
    (home / 'install_id').write_text('a'*32+'\n')
    out = cutover.initialize(client, home=str(profile), root_home=str(home), evidence=str(evidence))
    assert out['install_id'] == 'a'*32 and out['profile_home'] == str(profile)
    assert not (profile / 'install_id').exists()
    assert json.loads((evidence / 'manifest.json').read_text())['files'] == {}


@pytest.mark.parametrize('kind', ['identity', 'backup', 'manifest', 'receipt'])
def test_changed_identity_or_custody_refuses_before_network(setup, kind):
    home, evidence, client = setup
    initialize(setup)
    if kind == 'identity':
        (home / 'install_id').write_text('b'*32+'\n')
    elif kind == 'backup':
        (evidence / 'state.db').write_bytes(b'changed')
    elif kind == 'manifest':
        (evidence / 'manifest.json').write_text('{}')
    else:
        receipt = json.loads((home / '.direct-cutover.json').read_text())
        receipt['profile_home'] = '/other'
        (home / '.direct-cutover.json').write_text(json.dumps(receipt))
    calls = list(client.calls)
    with pytest.raises(ValueError):
        initialize(setup)
    assert client.calls == calls


def test_duplicate_evidence_no_identity_or_network(setup):
    home, evidence, client = setup
    evidence.mkdir()
    with pytest.raises(FileExistsError):
        initialize(setup)
    assert not (home / 'install_id').exists() and client.calls == []


def test_source_mutation_refuses_before_identity(setup, monkeypatch):
    home, _evidence, client = setup
    original = cutover.shutil.copyfileobj

    def mutate(source, destination):
        original(source, destination)
        (home / 'state.db').write_bytes(b'concurrent write')

    monkeypatch.setattr(cutover.shutil, 'copyfileobj', mutate)
    with pytest.raises(ValueError):
        initialize(setup)
    assert not (home / 'install_id').exists() and client.calls == []


def test_unknown_write_outcome_retains_receipt_for_explicit_retry(setup):
    home, evidence, client = setup
    client.failure = True
    with pytest.raises(ControlPlaneError):
        initialize(setup)
    assert len(client.calls) == 1
    identity = (home / 'install_id').read_bytes()
    assert (evidence / 'state.db').exists() and (home / '.direct-cutover.json').exists()
    client.failure = False
    assert initialize(setup)['ready'] is True
    assert (home / 'install_id').read_bytes() == identity
    assert client.calls[0][2] == client.calls[1][2]


@pytest.mark.parametrize('args', [[], ['initialize'], ['initialize', '--home', '/'],
                                 ['probe', '--home', '/', '--home', '/other', '--root-home', '/']])
def test_unnamed_cli_refuses(args):
    with pytest.raises(SystemExit) as exc:
        cutover.main(args)
    assert exc.value.code == 2


def test_noncanonical_symlink_and_foreign_profile_refuse(setup, tmp_path):
    home, evidence, client = setup
    alias = tmp_path / 'alias'
    alias.symlink_to(home, target_is_directory=True)
    for target in (str(alias), str(home)+'/../home', str(home)+'/'):
        with pytest.raises(ValueError):
            cutover.initialize(client, home=target, root_home=str(home), evidence=str(evidence))
    foreign = tmp_path / 'foreign'
    foreign.mkdir()
    with pytest.raises(ValueError):
        cutover.initialize(client, home=str(foreign), root_home=str(home), evidence=str(evidence))
    assert not evidence.exists() and client.calls == []


def test_probe_is_read_only(setup):
    home, evidence, client = setup
    (home / 'install_id').write_text('a'*32+'\n')
    client.body = {'instance_id': 'runtime'}
    owner = cutover.Owner('a'*32, str(home))
    assert cutover.probe(client, owner)['ready'] is True
    assert not evidence.exists() and not (home / '.direct-cutover.json').exists()
    assert [call[1] for call in client.calls] == [cutover.PREFIX+'readiness']


def test_shared_launcher_helper_never_allocates_epoch(tmp_path, monkeypatch):
    from hermes_cli import aurora_bootstrap
    home = tmp_path / 'isolated'
    home.mkdir()
    (home / 'install_id').write_text('a'*32+'\n')
    client = Client()
    monkeypatch.setattr(aurora_bootstrap, 'configured_client', lambda *_: client)
    result = aurora_bootstrap.ensure_home(home)
    assert result == dict(install_id='a'*32, profile_home=str(home), mode=cutover.MODE, ready=True)
    assert [call[1] for call in client.calls] == [cutover.ENSURE]
    assert client.epoch is None and not (home / 'state.db').exists()
    assert aurora_bootstrap.ensure_home(home) == result
    assert client.epoch is None


def test_shared_helper_missing_identity_requires_explicit_authorization(tmp_path, monkeypatch):
    from hermes_cli import aurora_bootstrap
    home = tmp_path / 'isolated'
    home.mkdir()
    client = Client()
    monkeypatch.setattr(aurora_bootstrap, 'configured_client', lambda *_: client)
    with pytest.raises(ValueError, match='not authorized'):
        aurora_bootstrap.ensure_home(home)
    assert client.calls == [] and not (home / 'install_id').exists()
    assert aurora_bootstrap.ensure_home(home, initialize_identity=True)['ready']
    assert client.epoch is None


def test_existing_epoch_is_not_reallocated(setup):
    _home, _evidence, client = setup
    client.epoch = 7
    initialize(setup)
    assert not any(call[1].endswith('/epochs') for call in client.calls)


def test_named_home_client_resolves_root_env(tmp_path, monkeypatch):
    root = tmp_path / 'root'
    profile = root / 'profiles' / 'alpha'
    profile.mkdir(parents=True)
    (root / 'aurora-cp.env').write_text('HERMES_CONTROL_PLANE_URL=http://127.0.0.1:4\nHERMES_CONTROL_PLANE_TOKEN=fixture-token\n')
    for name in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'HERMES_CONTROL_PLANE_TOKEN',
                 'HERMES_CP_API_TOKEN', 'HERMES_AURORA_CP_TOKEN'):
        monkeypatch.delenv(name, raising=False)
    client = cutover.configured_client(profile, root)
    assert client.base_url == 'http://127.0.0.1:4' and client.token == 'fixture-token'
