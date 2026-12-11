"""Typed lifecycle contracts, including a concurrent owner/attempt change."""
from copy import deepcopy

from tests.persistence.aurora.conftest import session_wire

import pytest

from persistence.aurora._base import Context
from persistence.aurora._subagents import AuroraSubagents
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.authority.subagents import SubagentState, SubagentWrite
from persistence.core.context import ProfileScope
from persistence.core.errors import Conflict, StoreUnavailable


class StateCP:
    base_url = 'http://fixture'
    _closed = False

    def __init__(self):
        self.rows, self.calls = {}, []
        self.before_write = None
        self.parent = session_wire('parent')

    def request(self, method, path, *, body=None, query=None, **kwargs):
        self.calls.append((method, path, deepcopy(body), deepcopy(query)))
        if path == '/v1/sessions/parent/latest-descendant':
            return {'session_id': 'parent'}
        if path == '/v1/sessions/parent':
            return {'session': deepcopy(self.parent)} if self.parent is not None else None
        assert path.startswith('/v1/state/subagents')
        sid = path.rsplit('/', 1)[-1]
        if path == '/v1/state/subagents':
            return {'items': list(deepcopy(self.rows).values()), 'next_cursor': None}
        if method == 'GET':
            return deepcopy(self.rows.get(sid))
        assert method == 'PUT'
        if self.before_write:
            hook, self.before_write = self.before_write, None
            hook()
        old = self.rows.get(sid)
        if body.get('create_only'):
            assert 'expected_metadata' not in body
            if old is not None:
                raise Conflict('subagent', sid)
        elif old is None or old['metadata'] != body['expected_metadata'] or old['status'] != body['expected_status']:
            raise Conflict('subagent', sid)
        self.rows[sid] = {'run_id': sid, 'metadata': deepcopy(body['metadata']), 'status': body['status']}
        return deepcopy(self.rows[sid])

    def close(self):
        self._closed = True


def setup_store(tmp_path):
    scope = ProfileScope(tmp_path, 'default')
    cp = StateCP()
    ctx = Context(cp, scope, False, runtime_scope=Owner('a' * 32, str(tmp_path)))
    return cp, AuroraSubagents(ctx)


def write(state=SubagentState.RESUMABLE):
    return SubagentWrite(state=state, pinned=True, stop_cause=None, owner_pid=11, owner_started_at=22,
        document={'auto_promised': True, 'auto_attempts': 0, 'parent_session_id': 'parent'}, expires_at=None)


def test_create_claim_start_checkpoint_and_shutdown(tmp_path):
    cp, store = setup_store(tmp_path)
    assert store.put_subagent(subagent_id='child', write=write(), expected=None, now=1)
    assert not store.put_subagent(subagent_id='child', write=write(), expected=None, now=2)
    claim = store.claim_auto_resume(subagent_id='child', expected_attempts=0, parent_session_id='parent',
        owner_pid=33, owner_started_at=44, now=3)
    assert claim.record.owner_pid == 33
    assert claim.record.document['auto_attempts'] == 1
    assert store.start_auto_resumed_run(subagent_id='child', write=write(SubagentState.RUNNING),
        expected=claim.record, owner_pid=33, now=4).written
    assert store.checkpoint_subagent(subagent_id='child', cwd='/work', repo_baselines={'repo': 'sha'}, now=5)
    assert store.mark_subagents_gateway_shutdown(owner_pid=11) == 1
    assert store.get_subagent(subagent_id='child').stop_cause == 'gateway_shutdown'
    assert all(body.get('expected_metadata') is not None or body.get('create_only')
               for method, _, body, _ in cp.calls if method == 'PUT')


def test_stale_observation_cannot_overwrite_new_owner_or_attempt(tmp_path):
    cp, store = setup_store(tmp_path)
    assert store.put_subagent(subagent_id='child', write=write(), expected=None, now=1)
    observed = store.get_subagent(subagent_id='child')
    def move():
        cp.rows['child']['metadata'].update(owner_pid=99, owner_started_at=100)
        cp.rows['child']['metadata']['document']['auto_attempts'] = 7
    cp.before_write = move
    assert not store.put_subagent(subagent_id='child', write=write(SubagentState.RUNNING), expected=observed, now=2)
    current = store.get_subagent(subagent_id='child')
    assert current.owner_pid == 99
    assert current.document['auto_attempts'] == 7


def test_unknown_write_outcome_is_not_replayed(tmp_path):
    cp, store = setup_store(tmp_path)
    def lost():
        raise StoreUnavailable('lost ACK')
    cp.before_write = lost
    with pytest.raises(StoreUnavailable):
        store.put_subagent(subagent_id='child', write=write(), expected=None)
    assert sum(method == 'PUT' for method, *_ in cp.calls) == 1


@pytest.mark.parametrize('phase', ['claim', 'confirm', 'start'])
@pytest.mark.parametrize('gone', [False, True])
def test_superseded_parent_cancels_auto_resume(tmp_path, phase, gone):
    cp, store = setup_store(tmp_path)
    assert store.put_subagent(subagent_id='child', write=write(), expected=None, now=1)
    if phase != 'claim':
        claim = store.claim_auto_resume(subagent_id='child', expected_attempts=0, parent_session_id='parent',
            owner_pid=33, owner_started_at=44, now=2)
        assert claim.record is not None
    cp.parent = None if gone else session_wire('parent', ended_at='2026-12-01T00:00:00+00:00', end_reason='user_reset')
    if phase == 'claim':
        result = store.claim_auto_resume(subagent_id='child', expected_attempts=0, parent_session_id='parent',
            owner_pid=33, owner_started_at=44, now=3)
        assert result.record is None and result.superseded
    elif phase == 'confirm':
        assert store.confirm_auto_start(subagent_id='child').startswith('Not continued:')
    else:
        result = store.start_auto_resumed_run(subagent_id='child', write=write(SubagentState.RUNNING),
            expected=claim.record, owner_pid=33, now=3)
        assert not result.written and result.cancelled
    record = store.get_subagent(subagent_id='child')
    assert record.state == SubagentState.SUPERSEDED
    assert not record.owed and 'auto_claim' not in record.document
    assert record.document['auto_attempts'] == (1 if phase == 'confirm' else 0)


def test_give_up_is_not_forwarded_to_the_retired_subagent_ledger(tmp_path):
    from types import SimpleNamespace
    from persistence.aurora._coordination import AuroraCoordination
    from persistence.authority.subagents import GiveUpOutcome

    cp, ledger = setup_store(tmp_path)
    store = AuroraCoordination(ledger._ctx, SimpleNamespace())
    assert store.put_subagent(subagent_id='child', write=write(), expected=None, now=1)
    def give_up(method, path, *, body=None, **kwargs):
        assert method == 'POST' and path == '/v1/state/subagents/child/give-up'
        assert body['reason'] == 'budget'
        return {'outcome': 'no_route'}
    cp.request = give_up
    assert store.give_up_auto_resume(subagent_id='child', reason='budget', completion=None, now=2) == GiveUpOutcome.NO_ROUTE


def test_session_supersession_clears_debts_and_records_manual_cancel(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace
    from persistence.aurora._coordination import AuroraCoordination

    _cp, ledger = setup_store(tmp_path)
    route = SimpleNamespace(parent_session_id='parent', origin_session='route', origin_ui_session_id='ui')
    ancillary = SimpleNamespace(get_delegation_route=lambda **kwargs: route)
    store = AuroraCoordination(ledger._ctx, ancillary)
    for sid, state in [('waiting', SubagentState.RESUMABLE), ('manual', SubagentState.CLAIMED),
                       ('expired', SubagentState.EXPIRED), ('running', SubagentState.RUNNING)]:
        value = write(state)
        assert store.put_subagent(subagent_id=sid, write=replace(value, document={**value.document, 'unit_id': 'unit'}),
                                  expected=None, now=1)
    assert store.supersede_subagents_for_session(note='reset', parent_session_id='other') == 0
    assert store.supersede_subagents_for_session(note='reset', parent_session_id='parent') == 3
    assert store.get_subagent(subagent_id='waiting').state == SubagentState.SUPERSEDED
    assert not store.get_subagent(subagent_id='expired').owed
    assert store.get_subagent(subagent_id='expired').state == SubagentState.EXPIRED
    assert store.get_subagent(subagent_id='running').state == SubagentState.RUNNING
    store.hand_back_subagent(subagent_id='manual', state=SubagentState.RESUMABLE, promised=True)
    manual = store.get_subagent(subagent_id='manual')
    assert manual.state == SubagentState.SUPERSEDED and not manual.owed
