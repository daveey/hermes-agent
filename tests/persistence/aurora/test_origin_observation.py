"""Composed observations keep typed facts disjoint from exact source records."""
import copy

import pytest

from persistence.aurora.coordination_cp.origin_observation import decode, read
from persistence.core.errors import PersistenceError, StoreUnavailable
from tests.persistence.aurora import test_typed_legacy_runtime as runtime
from tests.persistence.aurora import worker_graph_helpers as graph

ctx = runtime.ctx


@pytest.fixture
def envelope(ctx):
    ctx.envelope['session'].update(runtime_generation=0, runtime_revision=0)
    return dict(version=1, observed_at='2026-12-08T15:00:00+00:00', runtime=copy.deepcopy(ctx.envelope),
        graph=graph.empty(), conversation_id='root', children=[], admissions=[],
        native_turn_leases=[], imported_turn_leases=[])


def test_one_transport_cut_keeps_nonoriginal_labels(ctx, envelope):
    ctx.transport.request.side_effect = None
    ctx.transport.request.return_value = envelope
    observed = read(ctx, 'root')
    assert observed.runtime.record.session_id == 'root'
    assert observed.runtime.exact_originals_available is False
    assert observed.graph.authority['receipts'] == []  # absence is not invented policy
    assert observed.facts['admissions'] == []
    args, kw = ctx.transport.request.call_args
    assert args == ('POST','/v1/coordination/runtime/bindings/typed-legacy-origin/read')
    assert kw['body'] == ctx.coordination_owner.wire() | dict(session_id='root')
    assert ctx.transport.request.call_count == 1
    envelope['children'].append('late')
    assert observed.facts['children'] == []


@pytest.mark.parametrize('damage', ['version','naive','runtime','provenance','owner','clocks','children',
    'duplicate','status','generation','imported','lease_time','original'])
def test_invalid_cut_refuses_without_other_reads(ctx, envelope, damage):
    if damage == 'version': envelope['version'] = True
    if damage == 'naive': envelope['observed_at'] = '2026-12-08T15:00:00'
    if damage == 'runtime': envelope['runtime'] = None
    if damage == 'provenance': envelope['runtime']['provenance'] = 'source_original'
    if damage == 'owner': envelope['runtime']['session']['coordination_install_id'] = 'b'*32
    if damage == 'clocks': envelope['graph']['revisions']['authority'] = True
    if damage == 'children': envelope['children'] = [7]
    if damage == 'duplicate': envelope['children'] = ['child','child']
    if damage in ('status','generation'):
        envelope['admissions'] = [dict(admission_id='a', status='terminal' if damage == 'status' else 'queued',
                                      generation=True if damage == 'generation' else 0)]
    if damage == 'imported': envelope['imported_turn_leases'] = [dict(holder='extra',expires_at=99)]
    if damage == 'lease_time': envelope['native_turn_leases'] = [dict(holder='h', expires_at='bad')]
    if damage == 'original': envelope['runtime'] = dict(sessions=[],messages=[],receipts=[],routing=[])
    with pytest.raises(PersistenceError):
        decode(envelope, ctx.coordination_owner, 'root')
    ctx.transport.request.assert_not_called()


def test_unknown_is_observed_not_replayed_and_lost_read_never_retries(ctx, envelope):
    envelope['admissions'] = [dict(admission_id='unknown',status='unknown',generation=3)]
    observed = decode(envelope, ctx.coordination_owner, 'root')
    assert observed.facts['admissions'] == envelope['admissions']
    ctx.transport.request.side_effect = StoreUnavailable('lost read')
    with pytest.raises(StoreUnavailable): read(ctx, 'root')
    assert ctx.transport.request.call_count == 1


def test_missing_physical_owner_never_selects_label_route(ctx):
    ctx.coordination_owner = None
    with pytest.raises(PersistenceError): read(ctx, 'root')
    ctx.transport.request.assert_not_called()
