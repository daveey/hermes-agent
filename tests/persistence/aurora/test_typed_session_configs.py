"""Frozen config storage preserves exact policy bytes and owner scope."""
from copy import deepcopy
import hashlib
import json

import pytest

from persistence.aurora._session_configs import SessionConfigs, canonical
from persistence.aurora.coordination_cp.relational_receipts import RelationalReceipts
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import StoreUnavailable


class CP:
    def __init__(self):
        self.configs, self.receipts, self.calls = {}, {}, []

    def request(self, method, path, *, body=None, query=None, **kwargs):
        self.calls.append((method, path, deepcopy(body), deepcopy(query)))
        key = path.rsplit('/', 1)[-1]
        if path.startswith('/v1/state/session-configs/'):
            if method == 'PUT':
                assert key == hashlib.sha256(canonical(body['config']).encode()).hexdigest()
                self.configs[key] = {'config_hash': key, 'config': deepcopy(body['config'])}
            return deepcopy(self.configs.get(key))
        assert path.startswith('/v1/state/session-receipts/')
        if method == 'PUT':
            created = key not in self.receipts
            if not created:
                assert body['expected_receipt'] == self.receipts[key]
            self.receipts[key] = body['receipt']
            return {'receipt': body['receipt'], 'created': created}
        return {'receipt': self.receipts[key]} if key in self.receipts else None


def test_receipt_config_round_trip_and_cas_preserve_exact_frozen_string():
    cp = CP()
    owner = Owner('a' * 32, '/fixture')
    adapter = RelationalReceipts(cp, owner)
    frozen = '{ "value": 1.0, "value": 2, "unicode": "é" }'
    raw = json.dumps({'policy': {'config_json': frozen}, 'lineage': ['session']}, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    assert adapter.publish('session', raw)
    stored = json.loads(cp.receipts['session'])
    assert stored['policy']['config_json']['v'] == 2
    assert adapter.read('session') == raw
    changed = json.dumps({'policy': {'config_json': frozen}, 'lineage': ['session', 'child']}, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    assert not adapter.publish('session', changed, expected_receipt=raw)
    assert adapter.read('session') == changed
    assert all((body or query)['install_id'] == owner.install_id and
               (body or query)['profile_home'] == owner.profile_home for _, _, body, query in cp.calls)


@pytest.mark.parametrize('referenced', [False, True])
@pytest.mark.parametrize('change_policy', [False, True])
def test_adoption_preserves_stored_policy_representation(referenced, change_policy):
    cp = CP()
    adapter = RelationalReceipts(cp, Owner('a' * 32, '/fixture'))
    expected = json.dumps({'policy': {'config_json': '{ "unicode": "é" }'}, 'lineage': ['session']},
                          ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    stored = adapter.configs.encode_receipt(expected) if referenced else expected
    cp.receipts['session'] = stored
    proposed = json.loads(expected)
    proposed['lineage'].append('child')
    if change_policy:
        proposed['policy']['config_json'] = '{}'
    raw = json.dumps(proposed, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    original = cp.request
    writes_before = sum(method == 'PUT' for method, *_ in cp.calls)

    def request(method, path, *, body=None, query=None, **kwargs):
        if path.endswith('/adoption'):
            assert isinstance(body, dict)
            assert body['expected_receipt'] == stored
            assert body['expected_cut'] == 'cut'
            actual = json.loads(body['receipt'])
            if change_policy:
                assert actual['policy'] != json.loads(stored)['policy']
                raise StoreUnavailable('Policy change refused')
            assert actual['policy'] == json.loads(stored)['policy']
            assert actual['lineage'] == ['session', 'child']
            return {'receipt': body['receipt']}
        return original(method, path, body=body, query=query, **kwargs)

    cp.request = request
    if change_policy:
        with pytest.raises(StoreUnavailable, match='Policy change refused'):
            adapter.adopt('session', epoch=1, receipt=raw, expected_receipt=expected, expected_cut='cut')
    else:
        assert adapter.adopt('session', epoch=1, receipt=raw, expected_receipt=expected,
                             expected_cut='cut')['receipt'] == raw
    assert sum(method == 'PUT' for method, *_ in cp.calls) == writes_before


def test_config_numeric_hash_matches_jsonb_canonicalization():
    assert canonical({'a': 1.0, 'b': 1e-7, 'c': -0.0}) == '{"a":1,"b":0.0000001,"c":0}'


def test_missing_or_corrupt_config_fails_without_reconstruction():
    cp = CP()
    configs = SessionConfigs(cp, Owner('a' * 32, '/fixture'))
    with pytest.raises(StoreUnavailable):
        configs.get('a' * 64)
    key = configs.put({'config_json': '{}'})
    cp.configs[key]['config'] = {'config_json': 'changed'}
    with pytest.raises(StoreUnavailable):
        configs.get(key)


def test_oversized_config_refuses_before_http():
    cp = CP()
    with pytest.raises(StoreUnavailable):
        SessionConfigs(cp, Owner('a' * 32, '/fixture')).put({'config_json': 'x' * 65536})
    assert cp.calls == []


def test_receipt_with_large_prompt_in_request_stays_under_cp_receipt_cap_and_round_trips():
    # A worker's whole prompt (and non-ASCII text, which JSON-escapes larger) can ride the frozen
    # request/skills fields; the CP refuses a receipt above 64 KiB with 422 invalid_params.
    cp = CP()
    adapter = RelationalReceipts(cp, Owner('a' * 32, '/fixture'))
    request = json.dumps({'source': 'oneshot', 'extra_prompt': ('é\n"' * 30000) + 'x' * 70000}, sort_keys=True)
    assert len(request) > 2 * 65536
    policy = {'config_json': '{"a": 1}', 'request_json': request, 'skills_prompt': 'p' * 200000,
              'cwd': '/w', 'safe_mode': False, 'toolsets': ['a']}
    raw = json.dumps({'policy': policy, 'lineage': ['session']}, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    assert adapter.publish('session', raw)
    stored = cp.receipts['session']
    assert len(stored.encode('utf-8')) < 65536
    assert all(len(canonical(entry['config']).encode('utf-8')) <= 65536 for entry in cp.configs.values())
    assert json.loads(stored)['policy']['cwd'] == '/w'
    assert adapter.read('session') == raw
    # CAS against the decoded receipt still addresses the stored representation.
    changed = json.dumps({'policy': policy, 'lineage': ['session', 'child']}, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    assert not adapter.publish('session', changed, expected_receipt=raw)
    assert adapter.read('session') == changed


def test_small_request_json_stays_inline():
    cp = CP()
    adapter = RelationalReceipts(cp, Owner('a' * 32, '/fixture'))
    raw = json.dumps({'policy': {'request_json': '{"source":"cli"}'}}, sort_keys=True, separators=(',', ':'))
    adapter.publish('session', raw)
    assert cp.receipts['session'] == raw and cp.configs == {}


def test_missing_prompt_part_fails_closed():
    cp = CP()
    adapter = RelationalReceipts(cp, Owner('a' * 32, '/fixture'))
    adapter.publish('session', json.dumps({'policy': {'request_json': 'r' * 100000}}))
    cp.configs.pop(json.loads(cp.receipts['session'])['policy']['request_json']['parts'][1])
    with pytest.raises(StoreUnavailable):
        adapter.read('session')
