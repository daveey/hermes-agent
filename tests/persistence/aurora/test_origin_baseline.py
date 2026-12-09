"""A mutable physical display route is not the immutable publication baseline."""
import copy
import json
from dataclasses import replace

import pytest

from gateway.session import SessionEntry
from persistence.aurora.coordination_cp import origin_restore, origin_source
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_origin_restore as cold

retained = cold.retained
owner = cold.owner


@pytest.fixture
def prepared(retained, owner):
    from tests.persistence.aurora.legacy._local import LocalCoordination
    cut = cold.prepared.__wrapped__(retained, owner)
    owner.source = LocalCoordination(retained.local.home, read_only=True)
    yield cut
    owner.source.close()


def _saved_route(owner, *, edit=None):
    row = owner.state['authority']['routing'][0]
    entry = SessionEntry.from_dict(json.loads(row['entry_json']))
    entry.updated_at = entry.updated_at.replace(year=2027)
    entry.input_tokens = 42
    entry.display_name = 'note delivered'
    data = entry.to_dict()
    if edit is not None:
        edit(data)
    row['entry_json'] = json.dumps(data, indent=2)
    row['updated_at'] = 99


def test_normal_serialization_and_counters_keep_original_source_custody(retained, owner, prepared):
    r = retained
    frozen = origin_source.read(r.local, r.owner, r.sid, 7)
    original = copy.deepcopy(owner.state)
    _saved_route(owner)
    # The publication epoch and actual current owner epoch are independent.
    owner.state['authority']['epochs'][0]['epoch'] = 605
    r.local.write(lambda conn: conn.execute('UPDATE runtime_epoch SET epoch=1717'))
    result = origin_restore.read(owner.ctx, r.sid, epoch=605, source=owner.source)
    assert result.binding.entry == json.loads(r.raw)['entry']
    assert result.observation.graph.authority['routing'] == owner.state['authority']['routing']
    assert origin_source.read(r.local, r.owner, r.sid, 7) == frozen
    assert owner.state['authority']['receipts'] == original['authority']['receipts']
    assert owner.state['authority']['targets'] == original['authority']['targets']
    # This warm view is deliberately not a reusable execution guard.
    assert not hasattr(origin_restore.read_view(owner.ctx, r.sid, epoch=605, source=owner.source), 'observation')
    with pytest.raises(PersistenceError):
        origin_restore.read(owner.ctx, r.sid, epoch=1717, source=owner.source)


@pytest.mark.parametrize('damage', ['origin', 'scope', 'missing', 'alias', 'target', 'receipt',
    'security', 'resume', 'reset', 'model', 'unknown_field', 'bool_counter', 'negative_counter',
    'nonfinite_counter', 'duplicate_origin', 'duplicate_principal'])
def test_live_route_changes_do_not_expand_origin_authority(retained, owner, prepared, damage):
    _saved_route(owner)
    rows = owner.state['authority']
    row = rows['routing'][0]
    data = json.loads(row['entry_json'])
    if damage == 'origin': data['origin']['user_id'] = 'foreign'
    if damage == 'scope': row['scope'] = 'foreign'
    if damage == 'missing': rows['routing'] = []
    if damage == 'alias': rows['routing'].append(dict(row, scope='alias'))
    if damage == 'target': rows['targets'][0]['title'] = 'changed'
    if damage == 'receipt': rows['receipts'][0]['value'] += ' '
    if damage == 'security': data['yolo_toggle'] = True
    if damage == 'resume': data['resume_pending'] = True
    if damage == 'reset': data['prev_session_id'] = 'foreign'
    if damage == 'model': data['model_override'] = {'unexpected': 'discarded by sanitizer'}
    if damage == 'unknown_field': data['hidden_identity'] = 'foreign'
    if damage == 'bool_counter': data['input_tokens'] = True
    if damage == 'negative_counter': data['input_tokens'] = -1
    if damage == 'nonfinite_counter': data['input_tokens'] = float('inf')
    row['entry_json'] = json.dumps(data)
    if damage == 'duplicate_origin':
        row['entry_json'] = row['entry_json'][:-1] + ', "origin": ' + json.dumps(data['origin']) + '}'
    if damage == 'duplicate_principal':
        row['entry_json'] = row['entry_json'].replace('"user_id": "u"', '"user_id":"foreign","user_id":"u"')
    before = copy.deepcopy(owner.state)
    calls = owner.ctx.transport.request.call_count
    with pytest.raises(PersistenceError):
        origin_restore.read(owner.ctx, retained.sid, epoch=7, source=owner.source)
    assert owner.state == before
    assert owner.ctx.transport.request.call_count == calls + 1


@pytest.mark.parametrize('damage', ['trigger', 'missing_source', 'digest', 'source_epoch', 'frozen_owner'])
def test_source_failure_is_not_a_current_cut_fallback(retained, owner, prepared, damage):
    r = retained
    if damage == 'trigger':
        r.local.write(lambda conn: conn.execute('DROP TRIGGER retained_origin_gateway_routing_update_v1'))
    if damage == 'missing_source':
        # Existing physical bytes are still the exact published cut; they must not
        # replace missing authenticated local evidence on this explicit read path.
        r.local.path.rename(r.local.path.with_suffix('.retained'))
    if damage in ('digest', 'source_epoch'):
        mark = next(row for row in owner.state['authority']['receipts'] if row['key'].startswith('aurora.retained'))
        data = json.loads(mark['value'])
        data['sha256' if damage == 'digest' else 'source_epoch'] = '0'*64 if damage == 'digest' else 8
        mark['value'] = json.dumps(data)
    if damage == 'frozen_owner':
        owner.ctx.coordination_owner = replace(r.owner, install_id='b'*32)
        # The mocked wire still enforces physical owner, so use the pure validator
        # to qualify this independent baseline authentication predicate.
        with pytest.raises(PersistenceError):
            origin_restore.validate(prepared, r.owner, r.sid, epoch=7,
                frozen=replace(owner.frozen, owner=owner.ctx.coordination_owner))
        return
    before = copy.deepcopy(owner.state)
    with pytest.raises(PersistenceError):
        origin_restore.read(owner.ctx, r.sid, epoch=7, source=owner.source)
    assert owner.state == before
    if damage == 'missing_source':
        assert not r.local.path.exists()


@pytest.mark.parametrize('status', ['started', 'unknown'])
def test_display_change_never_relaxes_new_claim_busy_fence(retained, owner, prepared, status):
    _saved_route(owner)
    cut = copy.deepcopy(prepared)
    cut.graph.authority['routing'] = copy.deepcopy(owner.state['authority']['routing'])
    cut.facts['admissions'] = [dict(admission_id='a', status=status, generation=1)]
    frozen = origin_source.read(retained.local, retained.owner, retained.sid, 7)
    assert origin_restore.validate_view(cut, retained.owner, retained.sid, epoch=7, frozen=frozen).binding
    with pytest.raises(PersistenceError):
        origin_restore.validate(cut, retained.owner, retained.sid, epoch=7, frozen=frozen)