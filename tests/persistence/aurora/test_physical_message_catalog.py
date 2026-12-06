"""Owner-wide original transcript observations never infer readiness from absence."""
import copy
import hashlib
import json

import pytest

from persistence.core.errors import AuthorityRefusal, PermanentStoreError
from tests.persistence.aurora import test_physical_materialization_usage as helpers

opened = helpers.opened


def envelope():
    source = {'original': dict(sessions=[], messages=[], receipts=[], routing=[]), 'messages': [], 'sequence': 19}
    raw = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return dict(revisions=dict(metadata=1, authority=2, ledger=3, workers=4),
                source=source, cut=hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize('refusal', [None, 'storage_unavailable', 'stale_epoch'])
def test_empty_owner_observation_requires_complete_transcript_cut(opened, refusal):
    store, wire = opened
    original_request = wire.request
    def request(method, path, **kwargs):
        if path.endswith('/transcript/catalog/read'):
            wire.calls.append((method, path, copy.deepcopy(kwargs.get('body')), None))
            if refusal:
                raise AuthorityRefusal(refusal)
            return envelope()
        return original_request(method, path, **kwargs)
    wire.request = request
    if refusal:
        with pytest.raises(AuthorityRefusal, match=refusal):
            store.messages.original_messages()
    else:
        assert store.messages.original_messages() == ()
    assert len(wire.calls) == 2
    assert wire.calls[-1][1].endswith('/transcript/catalog/read')
    assert wire.calls[-1][2] == dict(install_id='a' * 32, profile_home=str(store.scope.profile_dir), epoch=3)


@pytest.mark.parametrize('damage', ['digest', 'sequence', 'partial'])
def test_empty_cut_malformed_is_not_empty_answer(opened, damage):
    store, wire = opened
    value = envelope()
    if damage == 'digest':
        value['cut'] = '0' * 64
    elif damage == 'sequence':
        value['source']['sequence'] = None
    else:
        del value['source']['original']['sessions']
    request = wire.request
    wire.request = lambda method, path, **kw: value if path.endswith('/transcript/catalog/read') else request(method, path, **kw)
    with pytest.raises(PermanentStoreError):
        store.messages.original_messages()


def test_owner_catalogue_absent_epoch_never_allocates(opened):
    store, wire = opened
    wire.epoch = None
    with pytest.raises(AuthorityRefusal, match='stale_epoch'):
        store.messages.original_messages()
    assert len(wire.calls) == 1 and wire.calls[0][1].endswith('/latest')
