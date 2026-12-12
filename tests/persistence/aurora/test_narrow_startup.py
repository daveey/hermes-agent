"""Physical startup verbs must never load unrelated raw policy history."""
from pathlib import Path

import pytest

from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora._base import Context
from persistence.core.context import ProfileScope
from persistence.aurora.coordination_cp.routing import CPRouting
from persistence.aurora.coordination_cp.profile_graph import ProfileTransaction
from persistence.aurora.coordination_cp.transaction import CoordinationClient, Owner
from persistence.core.errors import PermanentStoreError, StoreUnavailable


class Wire:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def request(self, method, path, *, body, **kw):
        self.calls.append((path, body))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


def transaction(wire):
    return ProfileTransaction(CoordinationClient(wire, Owner('a'*32, '/fixture')), read_only=False, paginated=True)


def page(rows, cursor=None, clock=1):
    return dict(revisions=dict.fromkeys(('metadata','authority','ledger','workers'), clock),
                pages={'authority.routing': dict(rows=rows, next=cursor)})


def row(key='r', scope=''):
    return dict(scope=scope, session_key=key, entry_json=' {"session_id":"s"} ', updated_at=1.0)


def test_routing_reads_only_routing_pages_and_retains_literal_entries():
    wire = Wire([page([row(), row('other', 'foreign')], 7), page([row('last')])])
    tx = transaction(wire)
    assert CPRouting(tx).load_routing_entries() == {'r': row()['entry_json'], 'last': row()['entry_json']}
    assert all(path.endswith('worker-graph/pages') and body['tables'] ==
               [dict(table='authority.routing', after=after, limit=256)]
               for (path, body), after in zip(wire.calls, (None, 7)))
    assert wire.calls[1][1]['expected_revisions'] == page([])['revisions']
    assert wire.calls[1][1]['tables'][0]['after'] == 7
    tx.close()
    with pytest.raises(StoreUnavailable):
        CPRouting(tx).load_routing_entries()
    assert len(wire.calls) == 2


@pytest.mark.parametrize('second', [page([row()]), page([], 7), page([row('last')], 7),
    page([row('last')], clock=2), {'rows': []}, page([{**row(), 'entry_json': None}])])
def test_routing_refuses_incomplete_or_corrupt_observation(second):
    wire = Wire([page([row()], 7), second])
    with pytest.raises(PermanentStoreError):
        CPRouting(transaction(wire)).load_routing_entries()
    assert len(wire.calls) == 2


def test_routing_unavailable_does_not_return_partial_map():
    wire = Wire([page([row()], 7), StoreUnavailable('offline')])
    with pytest.raises(StoreUnavailable):
        CPRouting(transaction(wire)).load_routing_entries()
    assert len(wire.calls) == 2


@pytest.mark.parametrize('reply', [dict(revision=2, handed_off={'owner':['s','telegram']}),
    dict(revision=True, handed_off={}), dict(revision=2, handed_off={'o':['s']}), {}, StoreUnavailable('unknown')])
def test_handoff_uses_one_typed_command_without_pre_read_or_replay(reply):
    wire = Wire([reply])
    tx = transaction(wire)
    bindings = CPBindings(tx, Context(wire, ProfileScope(Path('/fixture'), 'default'), read_only=False, coordination_owner=tx.client.owner))
    if reply == dict(revision=2, handed_off={'owner':['s','telegram']}):
        assert bindings.release_handed_off_receipts(epoch=1, lanes=frozenset({'telegram'})) == {'owner':('s','telegram')}
    else:
        with pytest.raises((PermanentStoreError, StoreUnavailable)):
            bindings.release_handed_off_receipts(epoch=1, lanes=frozenset({'telegram'}))
    assert len(wire.calls) == 1
    path, body = wire.calls[0]
    assert path.endswith('bindings/release-handed-off') and body['epoch'] == 1 and body['lanes'] == ['telegram']
    tx.read_only = True
    with pytest.raises(PermanentStoreError):
        bindings.release_handed_off_receipts(epoch=1, lanes=frozenset())
    assert len(wire.calls) == 1


def test_routing_retries_snapshot_admission_with_same_cursor_and_revision(monkeypatch):
    from hermes_cli.control_plane import ControlPlaneError
    from persistence.aurora.coordination_cp import graph_pages
    from persistence.core.errors import TransientStoreError
    sleeps = []
    monkeypatch.setattr(graph_pages, 'retry_sleep', sleeps.append)
    busy = TransientStoreError('busy')
    busy.__cause__ = ControlPlaneError('refused', status=503, detail={'detail': 'snapshot_read_busy'})
    wire = Wire([page([row()], 7), busy, page([row('last')])])
    tx = transaction(wire)
    assert set(CPRouting(tx).load_routing_entries()) == {'r', 'last'}
    assert len(wire.calls) == 3 and wire.calls[1] == wire.calls[2]
    assert wire.calls[2][1]['tables'][0]['after'] == 7
    assert wire.calls[2][1]['expected_revisions'] == page([])['revisions']
    assert sleeps == [0.05]
    tx.close()
