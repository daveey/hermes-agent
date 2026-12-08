"""No automatic publication replay, including committed-but-lost acknowledgements."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from persistence.aurora.coordination_cp import origin_reconciliation as reconcile
from persistence.aurora.coordination_cp import origin_source
from persistence.aurora.coordination_cp.typed_legacy_runtime import PROVENANCE, ENDPOINT
from persistence.core.errors import PersistenceError, StoreUnavailable
from tests.persistence.aurora import test_origin_source as source
from tests.persistence.aurora import worker_graph_helpers as graph

retained = source.retained


@pytest.fixture
def owner(retained):
    r = retained
    frozen = source.freeze(r)
    state = graph.empty()
    state['authority']['epochs'] = [dict(singleton=1, epoch=7, instance_id='fixture')]
    row = dict(id=r.sid, source='cli', started_at='2026-01-01T00:00:00+00:00', ended_at=None,
        runtime_generation=0, runtime_revision=0, coordination_install_id=r.owner.install_id,
        coordination_profile_home=r.owner.profile_home, metadata=dict(session_key=r.route, chat_id=r.sid, user_id='u',
            _cp_legacy_projection=dict(version=1, install_id=r.owner.install_id,
                provenance=PROVENANCE, representation='typed_legacy')))
    runtime = dict(representation='typed_legacy', provenance=PROVENANCE, exact_originals_available=False,
        session=row, messages_endpoint=ENDPOINT)
    owner = SimpleNamespace(state=state, lost=False, frozen=frozen, row=row)
    def request(method, path, **kw):
        assert method == 'POST'
        body = kw['body']
        assert all(body[key] == value for key,value in r.owner.wire().items())
        if path.endswith('/typed-legacy-origin/read'):
            return dict(version=1, observed_at='2026-12-08T15:00:00+00:00', runtime=copy.deepcopy(runtime),
                graph=copy.deepcopy(owner.state), conversation_id=r.sid, children=[], admissions=[],
                native_turn_leases=[], imported_turn_leases=[])
        if path.endswith('/worker-graph/read'):
            return copy.deepcopy(owner.state)
        assert path.endswith('/typed-legacy-origin/reconcile'), path
        assert body['expected_epoch'] == 7
        assert body['session_id'] == r.sid
        assert body['expected_runtime_generation'] == body['expected_runtime_revision'] == 0
        assert body['expected_identity'] == dict(session_key=r.route, user_id='u', chat_id=r.sid)
        assert body['expected_revisions'] == owner.state['revisions']
        owner.state = {key: copy.deepcopy(body[key]) for key in ('metadata','authority','ledger','workers')}
        owner.state['revisions'] = {key: value+1 for key,value in body['expected_revisions'].items()}
        if owner.lost:
            raise StoreUnavailable('COMMIT occurred but response disconnected')
        return dict(revisions=copy.deepcopy(owner.state['revisions']))
    owner.ctx = SimpleNamespace(coordination_owner=r.owner, transport=SimpleNamespace(request=Mock(side_effect=request)),
        require_writable=Mock())
    return owner


def publish(r, owner):
    return reconcile.publish(r.local, owner.ctx, r.sid, source_epoch=7, physical_epoch=7)


def test_raw_closure_is_published_once_and_epoch_is_not_allocated(retained, owner):
    r = retained
    cut = publish(r, owner)
    assert cut.runtime.record.session_id == r.sid
    rows = cut.graph.authority
    assert next(row['value'] for row in rows['receipts'] if row['key'].startswith(source.POLICY_PREFIX)) == r.raw
    assert rows['targets'] == owner.frozen.rows()['targets']
    assert rows['routing'] == owner.frozen.rows()['routing']
    assert rows['epochs'] == [dict(singleton=1, epoch=7, instance_id='fixture')]
    calls = owner.ctx.transport.request.call_count
    with pytest.raises(PersistenceError): publish(r, owner)
    assert owner.ctx.transport.request.call_count == calls
    assert reconcile.inspect(r.local, owner.ctx, r.sid, source_epoch=7).graph.wire() == cut.graph.wire()


def test_committed_lost_ack_does_not_reread_reduce_or_republish(retained, owner):
    r = retained
    owner.lost = True
    with pytest.raises(StoreUnavailable): publish(r, owner)
    calls = owner.ctx.transport.request.call_count
    assert calls == 3  # observation, graph snapshot, single publication
    committed = copy.deepcopy(owner.state)
    with pytest.raises(PersistenceError): publish(r, owner)
    assert owner.ctx.transport.request.call_count == calls
    assert owner.state == committed
    # Explicit operator/readback is allowed; not automatic retry of dispatch.
    assert reconcile.inspect(r.local, owner.ctx, r.sid, source_epoch=7).graph.authority['targets']
    assert owner.ctx.transport.request.call_count == calls+1


@pytest.mark.parametrize('damage', ['receipt','absent_marker','target','route','alias','shadow','epoch'])
def test_conflicting_destination_refuses_before_attempt(retained, owner, damage):
    r = retained
    rows = owner.frozen.rows()
    if damage == 'receipt': owner.state['authority']['receipts'] = [dict(rows['receipts'][0], value='foreign')]
    if damage == 'absent_marker': owner.state['authority']['receipts'] = [dict(key=source.RETIRED_PREFIX+r.sid, value='{}')]
    if damage == 'target': owner.state['authority']['targets'] = [dict(rows['targets'][0], owner_id='foreign')]
    if damage == 'route': owner.state['authority']['routing'] = [dict(rows['routing'][0], entry_json='foreign')]
    if damage == 'alias': owner.state['authority']['routing'] = [dict(rows['routing'][0],
        session_key='other-route', entry_json=json.dumps(dict(session_id=r.sid, session_key='other-route')))]
    if damage == 'shadow': owner.state['metadata']['entries'] = [dict(key=source.POLICY_PREFIX+r.sid, value='foreign')]
    if damage == 'epoch': owner.state['authority']['epochs'][0]['epoch'] = 8
    before = copy.deepcopy(owner.state)
    with pytest.raises(PersistenceError): publish(r, owner)
    assert owner.ctx.transport.request.call_count == 1
    assert owner.state == before
    assert not r.local.read(lambda c: origin_source.table_exists(c, reconcile.ATTEMPTS), default=False)


def test_destination_marker_without_complete_rows_is_not_success(retained, owner):
    r = retained
    publish(r, owner)
    owner.state['authority']['targets'] = []
    before = copy.deepcopy(owner.state)
    with pytest.raises(PersistenceError): reconcile.inspect(r.local, owner.ctx, r.sid, source_epoch=7)
    assert owner.state == before


def test_attempt_is_immutable_under_replace(retained, owner):
    r = retained
    publish(r, owner)
    def corrupt(c):
        c.execute(f'INSERT OR REPLACE INTO {reconcile.ATTEMPTS} SELECT session_id,payload_digest,99,guard FROM {reconcile.ATTEMPTS}')
    with pytest.raises(PersistenceError): r.local.write(corrupt)


@pytest.mark.parametrize('key', ['session_key', 'user_id', 'chat_id'])
@pytest.mark.parametrize('value', ['foreign', None])
def test_identity_mismatch_refuses_before_attempt(retained, owner, key, value):
    r = retained
    owner.row['metadata'][key] = value
    before = copy.deepcopy(owner.state)
    with pytest.raises(PersistenceError): publish(r, owner)
    assert owner.ctx.transport.request.call_count == 1
    assert owner.state == before
    assert not r.local.read(lambda c: origin_source.table_exists(c, reconcile.ATTEMPTS), default=False)


@pytest.mark.parametrize('damage', ['alias', 'identity'])
def test_changed_destination_cannot_pass_readback(retained, owner, damage):
    r = retained
    publish(r, owner)
    if damage == 'identity':
        owner.row['metadata']['user_id'] = 'foreign'
    else:
        owner.state['authority']['routing'].append(dict(owner.frozen.rows()['routing'][0],
            session_key='alias', entry_json=json.dumps(dict(session_id=r.sid, session_key='alias'))))
    before = copy.deepcopy(owner.state)
    with pytest.raises(PersistenceError):
        reconcile.inspect(r.local, owner.ctx, r.sid, source_epoch=7)
    assert owner.state == before


def test_unrelated_route_is_preserved(retained, owner):
    r = retained
    unrelated = dict(scope='', session_key='other', entry_json=json.dumps(dict(session_id='other')), updated_at=1)
    owner.state['authority']['routing'].append(unrelated)
    cut = publish(r, owner)
    assert unrelated in cut.graph.authority['routing']
