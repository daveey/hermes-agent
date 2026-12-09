"""Public Aurora settlement and unknown resolution keep bounded durable results."""
import copy
from pathlib import Path

import pytest

from persistence.authority.admissions import CapturedResult
from persistence.aurora._admissions import AuroraAdmissions
from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.receipt_storage import RESULT_TAG
from persistence.aurora.coordination_cp.snapshots import PATH
from persistence.core.context import ProfileScope
from persistence.core.errors import StoreUnavailable
from tests.persistence.aurora import test_receipt_snapshots as snapshots

owned_graph = snapshots.owned_graph
isolated_cp = snapshots.isolated_cp


class AdmissionWire:
    """Test-owned runtime table plus actual loopback immutable-object transport."""
    def __init__(self, transport):
        self.transport = transport
        self.calls = []
        self.row = dict(seq=1, admission_id='a', request_id='r', principal_id='p', session_id='s',
            payload_json={'text': 'new'}, intent='queue', status='started', outcome=None, owner_epoch=1, generation=2)
        self.fail_publication = False

    def request(self, method, path, **kwargs):
        if path.startswith(PATH):
            return self.transport.request(method, path, **kwargs)
        self.calls.append((method, path, copy.deepcopy(kwargs)))
        if path.endswith('/runtime/latest'):
            return dict(epoch=1, revision=1, instance_id='current')
        if method == 'PATCH':
            body = kwargs['body']
            self.row.update(status=body['status'], outcome=body['outcome'], result=body.get('result'))
            if self.fail_publication:
                raise StoreUnavailable('lost committed ACK')
            return {'admission': copy.deepcopy(self.row)}
        if path.endswith('admissions/read'):
            return dict(admissions=[copy.deepcopy(self.row)], has_more=False, next_after_seq=None)
        raise AssertionError((method, path, kwargs))


@pytest.fixture
def runtime(owned_graph):
    wire = AdmissionWire(owned_graph.remote.transport)
    owner = snapshots.client(owned_graph).owner
    ctx = Context(wire, ProfileScope(profile_dir=Path('/fixture'), name='p'), False, coordination_owner=owner)
    return AuroraAdmissions(ctx), wire, ctx, owned_graph


def result():
    return {'result': {'messages': [{'role': 'tool', 'content': 'tool bytes' * 200000}],
        'final_response': 'exact reply', '_turn_user_row': {'content': 'kept chaining input'}}, 'usage': {'tokens': 12}}


def test_settle_and_new_handle_replay_preserve_entire_result(runtime):
    repo, wire, ctx, graph = runtime
    original = result()
    repo.settle(epoch=1, admission_id='a', generation=2, outcome='completed', result=original)
    assert wire.row['result'].startswith(RESULT_TAG)
    assert len(wire.row['result'].encode()) < 2048
    assert graph.snapshot_calls and all(method == 'PUT' for method, _ in graph.snapshot_calls)
    assert len(wire.calls) == 1 and wire.calls[0][:2] == ('PATCH', '/v1/admissions/a')
    restored = AuroraAdmissions(ctx).settled_result(admission_id='a')
    assert restored.result == original
    assert any(method == 'GET' for method, _ in graph.snapshot_calls)


def test_unknown_captured_result_uses_same_codec(runtime):
    repo, wire, ctx, _ = runtime
    wire.row['status'] = 'unknown'
    captured = CapturedResult(outcome='completed', result=result())
    repo.resolve_unknown(epoch=1, admission_id='a', generation=2, captured=captured)
    assert wire.row['result'].startswith(RESULT_TAG)
    assert AuroraAdmissions(ctx).settled_result(admission_id='a').result == captured.result


def test_lost_settlement_ack_has_one_publication_and_durable_readback(runtime):
    repo, wire, ctx, _ = runtime
    wire.fail_publication = True
    with pytest.raises(StoreUnavailable):
        repo.settle(epoch=1, admission_id='a', generation=2, outcome='completed', result=result())
    assert len(wire.calls) == 1
    assert AuroraAdmissions(ctx).settled_result(admission_id='a').result == result()


def test_failed_object_publication_never_settles(runtime, monkeypatch):
    repo, wire, _, _ = runtime
    def fail(*args, **kwargs):
        raise StoreUnavailable('snapshot unavailable')
    monkeypatch.setattr(repo._results.snapshots.transport, 'request', fail)
    with pytest.raises(StoreUnavailable):
        repo.settle(epoch=1, admission_id='a', generation=2, outcome='completed', result=result())
    assert wire.calls == [] and wire.row['status'] == 'started'


def test_lost_captured_resolution_ack_replays_terminal_record(runtime):
    repo, wire, ctx, _ = runtime
    wire.row['status'] = 'unknown'
    wire.fail_publication = True
    captured = CapturedResult(outcome='completed', result=result())
    with pytest.raises(StoreUnavailable):
        repo.resolve_unknown(epoch=1, admission_id='a', generation=2, captured=captured)
    wire.fail_publication = False
    replay = AuroraAdmissions(ctx).resolve_unknown(epoch=1, admission_id='a', generation=2, captured=captured)
    assert replay.outcome == 'completed'
    assert sum(method == 'PATCH' for method, _, _ in wire.calls) == 1


def test_result_cap_is_prepublication_and_does_not_truncate(runtime, monkeypatch):
    import persistence.aurora.coordination_cp.receipt_storage as storage

    repo, wire, _, graph = runtime
    monkeypatch.setattr(storage, 'MAX_RESULT_BYTES', 100)
    with pytest.raises(StoreUnavailable, match='storage budget'):
        repo.settle(epoch=1, admission_id='a', generation=2, outcome='completed', result=result())
    assert wire.calls == [] and graph.snapshot_calls == []
