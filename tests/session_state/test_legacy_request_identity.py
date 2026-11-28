"""Canonical/legacy dedup requires the complete request owner, never a bare id."""
import pytest

import hermes_state_outcome as outcome
from hermes_session_state_requests import register_request_provider

OWNER = {'gatewayId': 'install:example', 'profile': 'default', 'storedSessionId': 'chat'}


@pytest.mark.parametrize('different', [None, 'gatewayId', 'profile', 'storedSessionId', 'request_id', 'unbound'])
def test_request_identity_through_collect_and_store(store, different):
    ref = dict(request_id='request-one', **OWNER)
    if different and different != 'unbound':
        ref[different] = 'foreign'
    item = dict(id='request-one', question='A legacy question', state='open', choices=[])
    if different != 'unbound':
        item['request_ref'] = ref
    outcome.register_outcome_provider('legacy', lambda sid: {'decision_items': [item]})
    dispose = register_request_provider('canonical', lambda context: [dict(
        requestId='request-one', owner=OWNER, state='withdrawn')])
    try:
        result = store.recompute('chat')
        assert [a['id'] for a in result['asks']] == ([] if different is None else ['request-one'])
        assert store.get('chat')['asks'] == result['asks']
    finally:
        dispose()


@pytest.mark.parametrize('ref', [None, False, [], {}, {'request_id': 'one'},
    *[dict(dict(request_id='one', **OWNER), **{field: invalid})
      for field in ('request_id', 'gatewayId', 'profile', 'storedSessionId')
      for invalid in ('', None, False, 17)]])
def test_malformed_bound_reference_is_unknown_not_empty(store, ref):
    item = dict(id='legacy', question='A legacy question', state='open', choices=[], request_ref=ref)
    outcome.register_outcome_provider('legacy', lambda sid: {'decision_items': [item]})
    result = store.recompute('chat')
    assert result['sources']['controls']['coverage'] == 'unknown'
    assert result['header']['status'] != 'done'


@pytest.mark.parametrize('ref', [None, False, [], 'request-one', 17])
def test_non_mapping_bound_reference_is_rejected_not_raised(ref):
    item = dict(id='legacy', question='A legacy question', state='open', choices=[], request_ref=ref)
    assert outcome._decision_item(item) is None
    item['request_ref'] = dict(request_id='request-one', **OWNER)
    assert outcome._decision_item(item)['request_ref'] == item['request_ref']
