"""Physical receipt ownership must dominate an auxiliary coordination handle."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from persistence.aurora._base import Context
from persistence.aurora._bindings import AuroraBindings
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal, PermanentStoreError
from tests.persistence.aurora.test_binding_receipts_physical import receipt


@pytest.mark.parametrize('value', [json.dumps(receipt()), None, '{bad', '[]'])
def test_owned_receipt_never_reads_local_state(tmp_path, value):
    calls = []
    owner = Owner('a' * 32, str(tmp_path))

    def request(method, path, *, body, **kwargs):
        calls.append((method, path, body))
        return {'value': value}

    def no_local(*args, **kwargs):
        pytest.fail('physical receipt consulted auxiliary SQLite')

    ctx = Context(SimpleNamespace(request=request), ProfileScope(profile_dir=tmp_path, name='default'),
                  False, coordination_owner=owner)
    bindings = AuroraBindings(SimpleNamespace(read=no_local), ctx)
    (tmp_path / 'state.db').touch()
    if value == json.dumps(receipt()):
        saved = bindings.receipt('logical')
        assert saved.session_id == 'logical'
        assert dict(saved.policy) == receipt()['policy']
    else:
        with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
            bindings.receipt('logical')
    assert calls == [('POST', '/v1/coordination/runtime/bindings/receipt/read', {
        **owner.wire(), 'session_id': 'logical',
    })]
    assert (tmp_path / 'state.db').stat().st_size == 0


@pytest.mark.parametrize('response', [{}, {'value': 1}, {'value': None, 'extra': True}, None])
def test_owned_receipt_rejects_malformed_response_without_local_fallback(tmp_path, response):
    def no_local(*args, **kwargs):
        pytest.fail('malformed remote response selected local receipt')

    ctx = Context(SimpleNamespace(request=lambda *a, **k: response),
                  ProfileScope(profile_dir=tmp_path, name='default'), False,
                  coordination_owner=Owner('a' * 32, str(tmp_path)))
    with pytest.raises(PermanentStoreError):
        AuroraBindings(SimpleNamespace(read=no_local), ctx).receipt('logical')


def test_owned_receipt_preserves_authority_refusal_without_retry(tmp_path):
    calls = []
    failure = AuthorityRefusal('owner_mismatch')

    def request(*args, **kwargs):
        calls.append(args)
        raise failure

    def no_local(*args, **kwargs):
        pytest.fail('remote refusal selected local receipt')

    ctx = Context(SimpleNamespace(request=request),
                  ProfileScope(profile_dir=Path(tmp_path), name='default'), False,
                  coordination_owner=Owner('a' * 32, str(tmp_path)))
    with pytest.raises(AuthorityRefusal) as raised:
        AuroraBindings(SimpleNamespace(read=no_local), ctx).receipt('logical')
    assert raised.value is failure
    assert len(calls) == 1
