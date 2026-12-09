"""Whole public lineage consumers against actual legacy SQL on disposable cuts."""
import copy
from dataclasses import replace

import pytest

from persistence.aurora._codec import session_record
from persistence.aurora._lineage import AuroraLineage
from persistence.core.errors import PersistenceError, StoreUnavailable
from tests._fixtures.persistence_sqlite.conversation._store import compression, messages, stored_reads
from tests.persistence.aurora import test_session_identity_physical as identity

cp = identity.cp
original_cp = identity.original_cp
owned_graph = identity.owned_graph
isolated_cp = identity.isolated_cp
row = identity.original.row


def public(cp):
    return AuroraLineage(cp.bindings._ctx)


READS = {
    'conversation_root': messages.get_conversation_root,
    'tool_rotation_root': compression.get_tool_rotation_root,
    'resolve_resume_target': messages.resolve_resume_session_id,
    'delegated_child_lineage_ids': stored_reads.transcript_lineage_ids,
}


@pytest.mark.parametrize('verb', READS)
@pytest.mark.parametrize('query', ['root', 'child', 'tip', 'absent', ''])
@pytest.mark.parametrize('config', [None, '{bad', '[]', '{"_delegate_from":"root"}',
    '{"_branched_from":"root"}', '{"_reset_from":"root"}',
    '{"_delegate_from":"old"}', '{"_delegate_from":"root","_delegate_from":null}'])
def test_actual_original_read_semantics(cp, verb, query, config):
    cp.sessions = [row('root', end_reason='compression'),
        row('child', parent_session_id='root', model_config=config, end_reason='compression'),
        row('tip', parent_session_id='child')]
    cp.messages = [dict(session_id='tip', timestamp=None)]
    with identity.oracle(cp) as holder:
        expected = READS[verb](holder, query)
    before = copy.deepcopy(cp.snapshot)
    result = getattr(public(cp), verb)(query)
    assert result == (tuple(expected) if isinstance(expected, list) else expected)
    assert cp.reads == 1 and cp.replaces == 0 and cp.snapshot == before


@pytest.mark.parametrize('parent_end', ['compression', 'branched', None])
@pytest.mark.parametrize('source', ['cli', 'tool', 'cron', 'subagent', 'kanban'])
@pytest.mark.parametrize('config', [{}, {'_reset_from':'root'}, {'_branched_from':'root'},
    {'_delegate_from':'other'}, {'parent_edge_kind':'card_working_session'}])
def test_compression_child_uses_supplied_record_and_original_parent(cp, parent_end, source, config):
    cp.sessions = [row('root', end_reason=parent_end), row('child', parent_session_id='unrelated')]
    # The caller supplies a record, not necessarily the stored child. Do not replace it by a GET.
    child = replace(session_record({'id':'child', 'source':source}),
                    parent_session_id='root', model_config=config)
    with identity.oracle(cp) as holder:
        expected = compression._is_compression_child_row(holder, dict(
            source=source, parent_session_id='root', model_config=config))
    assert public(cp).is_compression_child(child) is expected
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('verb', READS)
@pytest.mark.parametrize('query', ['s-0', 's-1019', 'missing', ''])
def test_cycles_dangling_parent_and_distinct_walk_bounds(cp, verb, query):
    cp.sessions = [row(f's-{i}', parent_session_id=f's-{i-1}', end_reason='compression') for i in range(1020)]
    cp.sessions[0]['parent_session_id'] = 's-1019'
    with identity.oracle(cp) as holder:
        expected = READS[verb](holder, query)
    assert getattr(public(cp), verb)(query) == (tuple(expected) if isinstance(expected, list) else expected)
    assert cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('verb', ['conversation_root', 'tool_rotation_root'])
def test_dangling_parent_and_missing_row_are_not_interchangeable(cp, verb):
    cp.sessions = [row('child', parent_session_id='absent')]
    with identity.oracle(cp) as holder:
        expected = READS[verb](holder, 'child')
    assert getattr(public(cp), verb)('child') == (tuple(expected) if isinstance(expected, list) else expected)


@pytest.mark.parametrize('source,config', [('tool', None), ('tool', '{"_reset_from":"root"}'),
    ('tool', '{"_branched_from":"old"}'), ('tool', '{"_branched_from":"root"}'),
    ('cli', None), ('tool', '{"_branched_from":"root","_branched_from":null}')])
def test_tool_rotation_root_retains_tool_specific_parent_rules(cp, source, config):
    cp.sessions = [row('root', source='tool', end_reason='compression'),
        row('child', source=source, parent_session_id='root', model_config=config)]
    with identity.oracle(cp) as holder:
        expected = compression.get_tool_rotation_root(holder, 'child')
    assert public(cp).tool_rotation_root('child') == expected


@pytest.mark.parametrize('reason', ['session_reset', 'session_switch', 'idle', 'daily', 'suspended',
    'resume_pending_expired', 'new_session', 'branched', None])
@pytest.mark.parametrize('key', ['same', 'other', '', None])
def test_resume_legacy_reset_filter_uses_exact_nonempty_peer_and_reset_reason(cp, reason, key):
    cp.sessions = [row('root', end_reason=reason, session_key='same'),
        row('child', parent_session_id='root', session_key=key)]
    cp.messages = [dict(session_id='child', timestamp=None)]
    with identity.oracle(cp) as holder:
        expected = messages.resolve_resume_session_id(holder, 'root')
    assert public(cp).resolve_resume_target('root') == expected
    assert cp.reads == 1


@pytest.mark.parametrize('config', [None, '{bad', "{'_branched_from':'root'}",
    '{"_branched_from":null,"_branched_from":"root"}',
    '{"_branched_from":"root","_branched_from":null}', '{"_reset_from":false}',
    '{"_delegate_from":[]}', '{"_delegate_from":"old-parent"}'])
def test_resume_json1_first_key_presence_and_invalid_json_rules(cp, config):
    cp.sessions = [row('root'), row('child', parent_session_id='root', model_config=config)]
    cp.messages = [dict(session_id='child', timestamp=b'invalid-epoch')]
    with identity.oracle(cp) as holder:
        expected = messages.resolve_resume_session_id(holder, 'root')
    assert public(cp).resolve_resume_target('root') == expected


@pytest.mark.parametrize('timestamps', [(None, 1.), (1., '0'), ('0', b'0'), (1., 1.)])
def test_resume_started_at_binary_order_and_id_tiebreak_not_activity(cp, timestamps):
    cp.sessions = [row('root'), row('a', parent_session_id='root', started_at=timestamps[0], last_activity_at=2000000000.),
                   row('z', parent_session_id='root', started_at=timestamps[1])]
    cp.messages = [dict(session_id='a', timestamp=None), dict(session_id='z', timestamp=None)]
    with identity.oracle(cp) as holder:
        expected = messages.resolve_resume_session_id(holder, 'root')
    assert public(cp).resolve_resume_target('root') == expected


def test_resume_deepest_messages_not_tip_or_leaf_and_depth_32(cp):
    cp.sessions = [row(f's-{i}', parent_session_id=f's-{i-1}') for i in range(40)]
    cp.messages = [dict(session_id=f's-{i}', timestamp=None) for i in (0, 5, 30, 32, 39)]
    with identity.oracle(cp) as holder:
        expected = messages.resolve_resume_session_id(holder, 's-0')
    assert expected == 's-30'
    assert public(cp).resolve_resume_target('s-0') == expected
    assert cp.reads == 1



def test_original_lineage_ties_require_source_row_order_provenance(cp):
    # CP's current original-cell cut sorts by binary ID. Two source orders
    # produce identical CP payloads but different legacy lineage choices.
    # Do not qualify lineage() by silently using that payload's array order.
    first = row('z-first', parent_session_id='root')
    second = row('a-second', parent_session_id='root')
    observations, answers = [], []
    for children in ((first, second), (second, first)):
        cp.sessions = [row('root', end_reason='compression'), *children]
        with identity.oracle(cp) as holder:
            holder.conn.execute('CREATE INDEX idx_sessions_parent ON sessions(parent_session_id)')
            answers.append(compression.get_compression_lineage(holder, 'root'))
        observations.append([{key: identity.original.tagged(value) for key, value in item.items()}
                             for item in sorted(cp.sessions, key=lambda item: item['id'])])
    assert observations[0] == observations[1]
    assert answers == [['root', 'z-first'], ['root', 'a-second']]


@pytest.mark.parametrize('verb', [*READS, 'is_compression_child'])
@pytest.mark.parametrize('status,payload', [(409,{'detail':{'reason':'storage_unavailable'}}),
    (409,{'detail':{'reason':'owner_mismatch'}}), (503,{'detail':'dead CP'}), (0,b''), (200,{})])
def test_unready_owner_malformed_unknown_reads_raise_without_fallback_or_replay(cp, verb, status, payload):
    cp.read_reply = status, payload
    argument = session_record({'id':'absent'}) if verb == 'is_compression_child' else 'absent'
    with pytest.raises(PersistenceError):
        getattr(public(cp), verb)(argument)
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('verb', [*READS, 'is_compression_child'])
def test_dead_cp_one_attempt_no_sqlite_or_projection(cp, verb, monkeypatch):
    calls = []
    def dead(method, path, **kwargs):
        calls.append(path)
        raise StoreUnavailable('dead CP')
    monkeypatch.setattr(cp.remote.transport, 'request', dead)
    argument = session_record({'id':'absent'}) if verb == 'is_compression_child' else 'absent'
    with pytest.raises(StoreUnavailable):
        getattr(public(cp), verb)(argument)
    from tests.persistence.aurora.listing_wire import METADATA_PATH
    assert calls == [METADATA_PATH]


def test_readonly_fresh_cut_and_no_projected_followup(cp, monkeypatch):
    prior = cp.remote.transport.request
    def request(method, path, **kw):
        from tests.persistence.aurora.listing_wire import METADATA_PATH
        assert path == METADATA_PATH
        return prior(method, path, **kw)
    monkeypatch.setattr(cp.remote.transport, 'request', request)
    repo = AuroraLineage(replace(cp.bindings._ctx, read_only=True))
    cp.sessions = [row('root'), row('child', parent_session_id='root')]
    cp.messages = [dict(session_id='child', timestamp=None)]
    assert repo.resolve_resume_target('root') == 'child'
    cp.messages = []
    assert repo.resolve_resume_target('root') == 'root'
    assert cp.reads == 2 and cp.replaces == 0
