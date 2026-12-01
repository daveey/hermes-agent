
"""Independent review probes; only disposable in-memory clients and tmp_path files."""
import copy
import pytest
from tests.hermes_cli import test_kanban_actionability_aurora_record as helpers
env = helpers.env
Client, blocked, card = helpers.Client, helpers.blocked, helpers.card
obligation, NOW, record, aurora = helpers.obligation, helpers.NOW, helpers.record, helpers.aurora


class SnapshotClient(Client):
    def get_card(self, cid):
        return copy.deepcopy(super().get_card(cid))


def test_changed_schedule_reason_invalidates_old_contract(env):
    client = SnapshotClient([card('t_1', 'scheduled', metadata={
        'schedule_reason': 'SCHEDULED_UNTIL=2026-12-02T02:00:00+00:00'})])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    assert record.recorded(client.cards['t_1']) is not None
    client.cards['t_1']['metadata']['schedule_reason'] = 'SCHEDULED_UNTIL=2026-12-03T02:00:00+00:00'
    assert aurora._wake_at(client.cards['t_1']['metadata']) is not None
    assert record.recorded(client.cards['t_1']) is None, 'old contract still certifies a changed supported wake'


def test_competing_apply_cannot_replace_first_recorded_contract(env):
    client = SnapshotClient([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    b = record.preview(client, 't_1', now=NOW, **obligation(deadline=NOW + 7200))
    original = client.update_card
    winner = []

    def interleave(cid, body):
        client.update_card = original
        winner.append(record.apply(client, b['op_id'], b['request_sha256'], now=NOW))
        return original(cid, body)

    client.update_card = interleave
    try:
        result = record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    except ValueError:
        result = None
    assert winner[0]['state'] == 'recorded'
    assert client.cards['t_1']['metadata'][record.KEY]['op_id'] == b['op_id'], (
        'first successful recorded obligation was silently overwritten by stale apply: ' + str(result))


def test_overlapping_escalations_emit_only_one_comment(env):
    client = SnapshotClient([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    original = client.add_comment
    results = []

    def interleave(cid, body, *, author='user', **kw):
        client.add_comment = original
        results.append(record.escalate(client, a['op_id'], a['request_sha256'], now=NOW + 3600))
        return original(cid, body, author=author, **kw)

    client.add_comment = interleave
    results.append(record.escalate(client, a['op_id'], a['request_sha256'], now=NOW + 3600))
    assert len(client.comments['t_1']) == 1, 'same op_id posted two owner escalations: ' + str(results)


@pytest.mark.parametrize('operation', ['apply', 'escalate'])
@pytest.mark.parametrize('capability', [None, 2])
def test_old_or_unsupported_server_never_receives_write(env, operation, capability):
    client = SnapshotClient([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    if operation == 'escalate':
        record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    before = len(client.patches)
    original = client.get_card

    def old(cid):
        response = original(cid)
        response['actionability_fence_version'] = capability
        return response

    client.get_card = old
    with pytest.raises(ValueError, match='fencing unavailable'):
        getattr(record, operation)(client, a['op_id'], a['request_sha256'], now=NOW + 3600)
    assert len(client.patches) == before and not client.comments


def test_comment_transport_preserves_atomic_fields(monkeypatch):
    from hermes_cli.aurora_kanban import AuroraKanbanClient
    client = object.__new__(AuroraKanbanClient)
    calls = []
    monkeypatch.setattr(client, '_request', lambda *args, **kw: calls.append((args, kw)) or {})
    client.add_comment('t_1', 'notice', author='cli', idempotency_key='actionability:aa-1', expected_version=7)
    assert calls == [(('POST', '/v1/cards/t_1/comments'), {'body': {
        'author': 'cli', 'body': 'notice', 'idempotency_key': 'actionability:aa-1', 'expected_version': 7}})]

