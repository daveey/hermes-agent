"""Rollback public orphan sweeps list and end only the retained physical home."""
import copy
import sqlite3
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from persistence.aurora import AuroraBackend
from persistence.aurora import _maintenance
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal, PersistenceError, StoreUnavailable
from persistence.housekeeping.maintenance import ORPHAN_REAP_END_REASON
from tests.persistence.aurora import listing_wire
from tests.persistence.aurora import test_catalog_metrics_physical as cells

LATEST = '/v1/coordination/runtime/latest'
NOW = 1700100000.0


class SweepTransport:
    """Bounded listing wire and lifecycle acknowledgements; no label routes."""

    def __init__(self, owner, original):
        self.owner = owner
        self.original = original
        self.calls = []
        self.epoch = 7
        self.failure = None
        self.damage = None
        self.updated = True

    def close(self):
        pass

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, copy.deepcopy(kwargs)))
        body = kwargs['body']
        stage = ('metadata' if path == listing_wire.METADATA_PATH else
                 'record' if path == listing_wire.PATH + 'record/read' else
                 'messages' if path == listing_wire.PATH + 'messages/page' else
                 'epoch' if path == LATEST else 'end')
        if stage == 'end':
            assert method == 'PATCH' and path.endswith('/lifecycle-state')
            assert body == dict(operation='end', end_reason=ORPHAN_REAP_END_REASON,
                                physical_owner=dict(self.owner, epoch=self.epoch))
        else:
            assert method == 'POST'
            assert {key: body[key] for key in self.owner} == self.owner
            assert 'profile_name' not in body
        if self.failure and stage == self.failure[0]:
            raise self.failure[1]
        if stage in ('metadata', 'record', 'messages'):
            result = listing_wire.respond(path, body, self.original)
            if self.damage == stage:
                result['version'] = 999
            return result
        if stage == 'epoch':
            return dict(epoch=self.epoch, revision=9, instance_id='retained-gateway')
        sid = unquote(path.split('/')[-2])
        if self.damage == 'end':
            return dict(updated=True, session=dict(identity=dict(id='foreign-session')))
        return dict(updated=self.updated, session=dict(identity=dict(id=sid)))


@pytest.fixture
def sweep(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    home = tmp_path / 'profiles' / 'coder'
    home.mkdir(parents=True)
    # Build source-original cells before forbidding all runtime SQLite, including
    # in-memory evaluators. The fixture supplies the real full session schema.
    with cells.database('empty') as conn:
        conn.executemany(
            'INSERT INTO sessions(id, source, started_at, last_activity_at, pinned, '
            'ended_at, profile_name) VALUES(?,?,?,?,?,?,?)',
            [
                ('orphan', 'desktop', NOW - 7200, NOW - 3600, 0, None, 'old-label'),
                ('pinned', 'tui', NOW - 7200, NOW - 3600, 1, None, 'old-label'),
                ('live', 'subagent', NOW - 7200, NOW - 3600, 0, None, 'old-label'),
                ('fresh-start', 'desktop', NOW - 60, None, 0, None, 'old-label'),
                ('fresh-activity', 'desktop', NOW - 7200, NOW - 60, 0, None, 'old-label'),
                ('other-source', 'telegram', NOW - 7200, NOW - 3600, 0, None, 'old-label'),
                ('already-ended', 'desktop', NOW - 7200, NOW - 3600, 0, NOW - 1800, 'old-label'),
            ],
        )
        original = cells.wire(conn)
    from persistence.sqlite.conversation._store.portability import _compact_session_cols
    _compact_session_cols(tmp_path)

    def no_sqlite(*args, **kwargs):
        pytest.fail('Sweep must not open persistent or in-memory SQLite')

    monkeypatch.setattr(sqlite3, 'connect', no_sqlite)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', no_sqlite)
    monkeypatch.setattr(_maintenance.time, 'time', lambda: NOW)
    transport = SweepTransport(dict(install_id='a' * 32, profile_home=str(home)), original)
    backends = []

    def open_store(*, read_only=False):
        backend = AuroraBackend(transport=transport, read_only=read_only)
        backends.append(backend)
        return backend.open(ProfileScope(home, 'coder'))

    try:
        yield SimpleNamespace(transport=transport, open=open_store, home=home)
    finally:
        for backend in backends:
            backend.close()


def invoke(store, **kwargs):
    return store.maintenance.sweep_orphaned_sessions(
        max_idle_seconds=600, exclude_ids=('live',), **kwargs)


def listing_paths(sweep):
    return [listing_wire.METADATA_PATH] + [
        listing_wire.PATH + route for _ in sweep.transport.original['sessions']
        for route in ('record/read', 'messages/page')]


@pytest.mark.parametrize('exclude_pinned', [True, False])
def test_public_rollback_sweep_selects_owner_and_fences_only_eligible_ends(sweep, exclude_pinned):
    store = sweep.open()
    assert sweep.transport.calls == []
    ended = invoke(store, exclude_pinned=exclude_pinned)
    expected = ('orphan',) if exclude_pinned else ('orphan', 'pinned')
    assert ended == expected
    assert [path for _, path, _ in sweep.transport.calls] == listing_paths(sweep) + [
        path for sid in expected for path in (LATEST, f'/v1/sessions/{sid}/lifecycle-state')]
    for method, path, kwargs in sweep.transport.calls:
        if method == 'PATCH':
            assert kwargs['body'] == dict(
                operation='end', end_reason=ORPHAN_REAP_END_REASON,
                physical_owner=dict(sweep.transport.owner, epoch=7))
        else:
            assert {k: kwargs['body'][k] for k in sweep.transport.owner} == sweep.transport.owner
    assert not list(sweep.home.rglob('*.db'))


def test_read_only_sweep_refuses_before_listing_or_epoch_observation(sweep):
    with pytest.raises(PersistenceError):
        invoke(sweep.open(read_only=True))
    assert sweep.transport.calls == []


def test_sweep_without_epoch_never_allocates_or_ends(sweep):
    sweep.transport.epoch = None
    with pytest.raises(AuthorityRefusal, match='stale_epoch'):
        invoke(sweep.open(), exclude_pinned=True)
    assert [path for _, path, _ in sweep.transport.calls] == listing_paths(sweep) + [LATEST]


@pytest.mark.parametrize('stage', ['metadata', 'epoch', 'end'])
@pytest.mark.parametrize('reason', ['owner_mismatch', 'stale_epoch', 'storage_unavailable'])
def test_sweep_refusal_is_propagated_without_retry_or_label_fallback(sweep, stage, reason):
    refusal = (StoreUnavailable(reason) if reason == 'storage_unavailable'
               else AuthorityRefusal(reason))
    sweep.transport.failure = stage, refusal
    with pytest.raises(type(refusal)) as caught:
        invoke(sweep.open(), exclude_pinned=True)
    assert caught.value is refusal
    expected = ([listing_wire.METADATA_PATH] if stage == 'metadata' else
                listing_paths(sweep) + [LATEST] +
                (['/v1/sessions/orphan/lifecycle-state'] if stage == 'end' else []))
    assert [path for _, path, _ in sweep.transport.calls] == expected


@pytest.mark.parametrize('stage', ['metadata', 'end'])
def test_sweep_malformed_observation_or_ack_refuses_without_fallback(sweep, stage):
    sweep.transport.damage = stage
    with pytest.raises(PersistenceError):
        invoke(sweep.open(), exclude_pinned=True)
    expected = ([listing_wire.METADATA_PATH] if stage == 'metadata' else
                listing_paths(sweep) + [LATEST, '/v1/sessions/orphan/lifecycle-state'])
    assert [path for _, path, _ in sweep.transport.calls] == expected


def test_sweep_does_not_report_an_unmodified_session_as_ended(sweep):
    sweep.transport.updated = False
    assert invoke(sweep.open(), exclude_pinned=True) == ()
    assert [path for _, path, _ in sweep.transport.calls] == listing_paths(sweep) + [
        LATEST, '/v1/sessions/orphan/lifecycle-state']
