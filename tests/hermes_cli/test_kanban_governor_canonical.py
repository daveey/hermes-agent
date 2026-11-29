"""Authenticated canonical census + actual SQLite consumer qualification."""
from copy import deepcopy
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_governor_canonical as canonical
from hermes_cli import kanban_governor_observation as obs
from tests.hermes_cli import test_kanban_governor_observation as helpers

source = helpers.source


class Hub:
    def __init__(self):
        self.ident = SimpleNamespace(gateway='gateway-a')
        self.head = 10
        self.rows = []
        self.incarnation = 'board-generation-a'
        self.reservations = 0
        self.after_page = None

    def _call(self, method, path):
        assert self.reservations == 0, 'network under SQLite reservation'
        return dict(board_incarnation=self.incarnation, gateway_principal='authenticated-a')

    def snapshot_page(self, board, table, after=''):
        assert self.reservations == 0, 'network under SQLite reservation'
        page = dict(table=table, head=self.head, more=False, rows=deepcopy(self.rows), next='')
        if self.after_page:
            self.after_page(self)
        return page

    def changes(self, board, since, limit):
        assert self.reservations == 0, 'network under SQLite reservation'
        return dict(head=self.head, next=self.head, more=False, changes=[])


@pytest.fixture
def synced(source, monkeypatch):
    conn, path, _ = source
    conn.execute('CREATE TABLE kanban_sync_state(board_id TEXT,gateway_id TEXT,mode TEXT,cursor INTEGER,applying INTEGER)')
    conn.execute("INSERT INTO kanban_sync_state VALUES('default','gateway-a','shadow',10,0)")
    conn.execute('CREATE TABLE kanban_sync_outbox(op_id TEXT)')
    hub = Hub()
    real_reader = obs._reader

    @contextmanager
    def reader(*args):
        with real_reader(*args) as state:
            hub.reservations += 1
            try:
                yield state
            finally:
                hub.reservations -= 1

    monkeypatch.setattr(obs, '_reader', reader)
    return conn, path, hub


def test_canonical_empty_and_observed_open_positive(synced):
    conn, _, hub = synced
    empty = helpers.sample(synced)
    assert helpers.consume(synced, empty)['kind'] == 'no_open_work'
    conn.execute("INSERT INTO tasks VALUES('review','review','owner-worker',1)")
    hub.rows = [dict(id='review', uid='review', status='review', assignee='owner-worker', version=1)]
    doc = helpers.sample(synced)
    result = helpers.consume(synced, doc)
    assert result['rule_observations'] == {'unassigned': {'review': {'verdict': 'pass'}}}
    assert result['globals_observed'] == [] and result['task_charges'] is None


def test_partial_replica_cannot_issue_empty_certificate(synced):
    hub = synced[2]
    hub.rows = [dict(id='remote-new', uid='remote-new', status='ready', assignee='worker', version=1)]
    with pytest.raises(ValueError, match='incomplete replica'):
        helpers.sample(synced)


def test_moving_canonical_cut_and_remote_aba_after_publication(synced):
    hub = synced[2]
    hub.after_page = lambda h: setattr(h, 'head', h.head + 1)
    with pytest.raises(ValueError, match='revision mismatch'):
        helpers.sample(synced)
    hub.after_page = None
    hub.head = 10
    doc = helpers.sample(synced)
    # A new task was created and then terminal/deleted remotely. Same census,
    # different canonical feed revision: it must not reuse the empty evidence.
    hub.head = 12
    with pytest.raises(ValueError, match='revision'):
        helpers.consume(synced, doc)


@pytest.mark.parametrize('field,value', [('board_id','other'), ('gateway_id','other'), ('applying',1), ('cursor',9)])
def test_source_identity_and_cursor_are_revalidated(synced, field, value):
    synced[0].execute(f'UPDATE kanban_sync_state SET {field}=?', (value,))
    with pytest.raises(ValueError, match='identity mismatch'):
        helpers.sample(synced)


def test_pending_writes_are_not_canonical_empty(synced):
    synced[0].execute("INSERT INTO kanban_sync_outbox VALUES('pending-ingress')")
    with pytest.raises(ValueError, match='unsettled'):
        helpers.sample(synced)


def test_canonical_incarnation_replacement(synced):
    doc = helpers.sample(synced)
    synced[2].incarnation = 'replacement'
    with pytest.raises(ValueError, match='changed'):
        helpers.consume(synced, doc)


@pytest.mark.parametrize('mutation', [
    lambda p: p.update(table='foreign'),
    lambda p: p.update(head=True),
    lambda p: p.update(more=None),
    lambda p: p.update(rows=None),
    lambda p: p.update(more=True, next=''),
    lambda p: p.update(more=True, next='z'),
    lambda p: p.update(more=True, next='z', rows=[dict(id='a', uid='a', status='done', assignee=None, version=1)]),
    lambda p: p.update(rows=[dict(id='x', uid='x', status='unknown', assignee=None, version=1)]),
])
def test_malformed_incomplete_canonical_pages(synced, mutation):
    hub = synced[2]
    original = hub.snapshot_page

    def changed(*args, **kwargs):
        page = original(*args, **kwargs)
        mutation(page)
        return page

    hub.snapshot_page = changed
    with pytest.raises(ValueError):
        canonical.read(hub, 'default')


def test_canonical_principal_rebinding_invalidates_old_evidence(synced):
    hub = synced[2]
    doc = helpers.sample(synced)
    original = hub._call
    hub._call = lambda *a, **k: {**original(*a, **k), 'gateway_principal': 'different-authenticated-principal'}
    with pytest.raises(ValueError, match='changed'):
        helpers.consume(synced, doc)


def test_new_work_during_publication_is_rejected(synced, monkeypatch):
    conn, _, _ = synced
    original = obs.observe_rows

    def ingress(rows):
        conn.execute("INSERT INTO tasks VALUES('new-after-begin','ready','worker',1)")
        return original(rows)

    # _capture returns only after its source transaction is revalidated; sample
    # must ALSO revalidate after pure evaluation, immediately before publication.
    monkeypatch.setattr(obs, 'observe_rows', ingress)
    with pytest.raises(ValueError, match='changed|mismatch'):
        helpers.sample(synced)
