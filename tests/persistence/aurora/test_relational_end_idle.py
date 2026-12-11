"""Rollback relational bindings end idle physical targets through typed lifecycle HTTP."""
import copy
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.relational_bindings import RelationalBindings
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import FenceStale, PermanentStoreError, StoreUnavailable

OWNER = Owner('a' * 32, '/fixture')


class Transport:
    def __init__(self):
        self.calls = []
        self.epoch = 7
        self.row = dict(id='target', profile_name='work', ended_at=None, metadata={})
        self.reply = None
        self.failure = None

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, copy.deepcopy(kwargs)))
        if path == '/v1/runtime/epochs/latest':
            return {'epoch': self.epoch}
        if method == 'GET' and path == '/v1/sessions/target':
            return {'session': copy.deepcopy(self.row)}
        assert (method, path) == ('PATCH', '/v1/sessions/target/lifecycle-state')
        self.row.update(ended_at='2026-01-01T00:00:00+00:00', end_reason=kwargs['body']['end_reason'])
        if self.failure:
            raise self.failure
        return self.reply if self.reply is not None else {'updated': True, 'session': {'identity': {'id': 'target'}}}


@pytest.fixture
def idle():
    transport = Transport()
    scope = ProfileScope(profile_dir=Path('/fixture'), name='work')
    session_ctx = Context(transport, scope, False, runtime_scope=OWNER, rollback_owner=OWNER)
    ctx = Context(transport, scope, False, coordination_owner=OWNER)
    state = SimpleNamespace(workers={'executions': []})
    transaction = SimpleNamespace(_lock=threading.RLock(), client=SimpleNamespace(owner=OWNER), ensure_open=Mock())

    def read(prepare, *, write):
        assert write is False  # no graph publication or epoch allocation
        return prepare(state)(state)

    transaction.run_prepared = Mock(side_effect=read)
    return RelationalBindings(transaction, ctx, session_ctx=session_ctx), transport, state


def end(bindings, **kwargs):
    return bindings.end_idle(epoch=7, session_id='root', target_id='target', reason='cli_close', **kwargs)


def test_idle_end_uses_target_typed_owner_and_preserves_first_reason(idle):
    bindings, transport, _ = idle
    assert end(bindings) == 1
    assert bindings.end_idle(epoch=7, session_id='root', target_id='target', reason='other') == 0
    assert transport.row['end_reason'] == 'cli_close'
    writes = [call for call in transport.calls if call[0] == 'PATCH']
    assert len(writes) == 1
    assert writes[0][2]['body'] == dict(operation='end', end_reason='cli_close', **OWNER.wire())
    assert transport.calls[0] == ('GET', '/v1/runtime/epochs/latest', {
        'query': dict(profile_name='work', **OWNER.wire()), 'entity': 'runtime_epoch'})


@pytest.mark.parametrize('sid', ['root', 'target'])
@pytest.mark.parametrize('status', ['registered', 'running', 'unknown'])
def test_active_worker_on_either_identity_keeps_target_open(idle, sid, status):
    bindings, transport, state = idle
    state.workers['executions'].append(dict(session_id=sid, status=status))
    assert end(bindings) == 0
    assert transport.row['ended_at'] is None
    assert [path for _, path, _ in transport.calls] == ['/v1/runtime/epochs/latest']


def test_terminal_and_unrelated_workers_do_not_block(idle):
    bindings, _, state = idle
    state.workers['executions'] = [dict(session_id='target', status='terminal'),
                                    dict(session_id='other', status='running')]
    assert end(bindings) == 1


@pytest.mark.parametrize('current', [8, None, True])
def test_stale_epoch_refuses_before_session_read_or_write(idle, current):
    bindings, transport, _ = idle
    transport.epoch = current
    with pytest.raises(FenceStale):
        end(bindings)
    assert [path for _, path, _ in transport.calls] == ['/v1/runtime/epochs/latest']
    assert transport.row['ended_at'] is None


def test_missing_target_is_noop(idle):
    bindings, transport, _ = idle
    transport.row = None
    assert end(bindings) == 0
    assert all(method != 'PATCH' for method, _, _ in transport.calls)


@pytest.mark.parametrize('reply', [{}, {'updated': 1}, {'updated': 'yes'}])
def test_malformed_write_ack_is_not_replayed(idle, reply):
    bindings, transport, _ = idle
    transport.reply = reply
    with pytest.raises(PermanentStoreError):
        end(bindings)
    assert sum(method == 'PATCH' for method, _, _ in transport.calls) == 1


def test_unknown_write_outcome_escapes_without_retry(idle):
    bindings, transport, _ = idle
    transport.failure = StoreUnavailable('lost acknowledgement')
    with pytest.raises(StoreUnavailable):
        end(bindings)
    assert sum(method == 'PATCH' for method, _, _ in transport.calls) == 1


@pytest.mark.parametrize('source,reason,expected', [('cli', 'cli_close', 'cli_close'),
                                                 ('acp', 'cli_close', 'acp_disconnect')])
def test_last_viewer_disconnect_reaches_relational_end_idle(idle, monkeypatch, source, reason, expected):
    from gateway.session_acp_lifecycle import end_idle_viewer_session

    bindings, transport, _ = idle
    monkeypatch.setattr(bindings, 'receipt', lambda sid: SimpleNamespace(policy={'source': source}, entry={'session_id': 'target'}))
    store = SimpleNamespace(bindings=bindings)
    authority = SimpleNamespace(epoch=7, sessions={}, persistence=store)
    monkeypatch.setattr('gateway.session_acp_lifecycle.authority_persistence', lambda authority: store)
    assert end_idle_viewer_session(authority, 'root', reason)
    assert transport.row['end_reason'] == expected
    assert not end_idle_viewer_session(authority, 'root', reason)


@pytest.mark.parametrize('reply', [
    {'updated': True, 'session': None},
    {'updated': True, 'session': {'identity': {'id': 'other'}}},
    {'updated': False, 'session': {}},
])
def test_mismatched_acknowledgement_is_refused_without_replay(idle, reply):
    bindings, transport, _ = idle
    transport.reply = reply
    with pytest.raises(PermanentStoreError):
        end(bindings)
    assert sum(method == 'PATCH' for method, _, _ in transport.calls) == 1


def test_concurrent_already_ended_acknowledgement_is_noop(idle):
    bindings, transport, _ = idle
    transport.reply = {'updated': False, 'session': {'identity': {'id': 'target'}}}
    assert end(bindings) == 0


def test_read_only_session_handle_refuses_before_http(idle):
    bindings, transport, _ = idle
    bindings._session_ctx = replace(bindings._session_ctx, read_only=True)
    with pytest.raises(PermanentStoreError, match='read-only'):
        end(bindings)
    assert transport.calls == []


@pytest.mark.parametrize('epoch', [0, True, None])
def test_invalid_caller_epoch_refuses_before_http(idle, epoch):
    bindings, transport, _ = idle
    with pytest.raises(FenceStale):
        bindings.end_idle(epoch=epoch, session_id='root', target_id='target', reason='cli_close')
    assert transport.calls == []


@pytest.mark.parametrize('current', [7, 8, None])
def test_primary_uses_caller_epoch_without_upgrading_it(idle, monkeypatch, current):
    from persistence.core.errors import AuthorityRefusal

    bindings, transport, _ = idle
    bindings._session_ctx = bindings._ctx
    observe = Mock(return_value={'epoch': current})
    monkeypatch.setattr('persistence.aurora._runtime_physical.observation', observe)
    get = Mock(return_value=SimpleNamespace(ended_at=None))
    monkeypatch.setattr('persistence.aurora._sessions.AuroraSessions.get', get)
    if current == 7:
        assert end(bindings) == 1
        assert transport.calls[0][2]['body'] == {
            'operation': 'end', 'end_reason': 'cli_close',
            'physical_owner': {**OWNER.wire(), 'epoch': 7},
        }
    else:
        with pytest.raises(AuthorityRefusal, match='stale_epoch'):
            end(bindings)
        get.assert_not_called()
        assert transport.calls == []
    observe.assert_called_once_with(bindings._ctx)
