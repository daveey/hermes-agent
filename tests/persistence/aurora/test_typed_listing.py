"""Explicit typed observational callers over controlled authenticated HTTP."""
import copy

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.aurora.coordination_cp.listing_observation import ListingObservation
from persistence.aurora.coordination_cp.original_cells import OriginalObservation, scalar
from persistence.aurora.coordination_cp.typed_listing import BASE, PROVENANCE, MARKERS
from persistence.conversation.sessions import SessionCountQuery, SessionQuery, SessionWindow
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import listing_wire, test_catalog_listing_physical as listing

cp = listing.cp
loopback_only = listing.loopback_only


def install(cp, *, count=3):
    with listing.database('normal') as conn:
        cp.value = listing.wire(conn)
    original = cp.value['source']['transcript']['original']
    templates = listing_wire.respond(listing_wire.METADATA_PATH, dict(after=None, limit=100), original)['sessions']
    rows = []
    for index in range(count):
        item = copy.deepcopy(templates[index % len(templates)])
        row = {k: scalar(v) for k, v in item['session'].items()}
        row.update(id=f't-{index:03}', parent_session_id=None, source_row_order=None,
            source='desktop', created_source='desktop', session_key='selected' if index == 0 else 'other',
            end_reason=None, model_config={}, model_config_keys=['unused'], legacy_lineage_markers={},
            git_repo_root='/work', cwd='/work/sub', hidden=False, archived=False, pinned=False)
        item.update(representation='typed_legacy', provenance=PROVENANCE, exact_originals_available=False,
            session=row, activity=dict(message_count=1, has_messages=True, trusted_message_at=1700000000.))
        rows.append(item)
    cp.typed_rows = rows
    def respond(path, body):
        if path == listing_wire.METADATA_PATH:
            candidates = [r for r in cp.typed_rows if body['after'] is None or r['session']['id'] > body['after']]
            page = copy.deepcopy(candidates[:body['limit']])
            return dict(version=2, sessions=page,
                next_cursor=page[-1]['session']['id'] if len(candidates) > body['limit'] else None)
        sid = body['session_id']
        observed = next(r['session'] for r in rows if r['session']['id'] == sid)
        if path.endswith(BASE + 'read'):
            source = dict(observed, coordination_install_id='b'*32,
                coordination_profile_home=str(cp.ctx.scope.profile_dir),
                metadata=dict(model_config=observed['model_config'], end_reason=observed['end_reason'],
                              session_key=observed['session_key']), started_at='2023-11-14T22:13:20+00:00',
                ended_at=None, last_activity_at=None)
            return dict(representation='typed_legacy', provenance=PROVENANCE,
                exact_originals_available=False, session=source,
                messages_endpoint='/v1/coordination/'+BASE+'messages/read')
        if path.endswith(BASE + 'messages/read'):
            candidates = [dict(id=i, representation='typed', message=dict(id=i, message_uid=f'm-{i}',
                session_id=sid, role='user' if i == 1 else 'assistant', content='preview' if i == 1 else 'reply',
                tool_call_id=None, tool_calls=None, tool_name=None, created_at='2023-11-14T22:13:20Z',
                token_count=0, metadata={})) for i in range(1, 206) if i > body['after']]
            page = candidates[:body['limit']]
            return dict(messages=page, next_cursor=page[-1]['id'] if len(candidates) > body['limit'] else None)
        raise AssertionError(path)
    cp.respond = respond
    return rows


def test_public_typed_list_selected_only_and_paginated(cp):
    install(cp, count=205)
    entries = AuroraSessions(cp.ctx).list_sessions(
        SessionQuery(session_key='selected', include_children=True), SessionWindow(limit=1))
    assert len(entries) == 1 and entries[0].session.session_id == 't-000'
    assert entries[0].preview == 'preview'
    metadata = [b for p, b in cp.requests if p == listing_wire.METADATA_PATH]
    assert len(metadata) == 1 and metadata[0]['limit'] == 1000
    selected = [(p, b) for p, b in cp.requests if p != listing_wire.METADATA_PATH]
    assert len(selected) == 4 and all(b['session_id'] == 't-000' for _, b in selected)
    assert all('/receipts/' not in p and '/catalog/' not in p for p, _ in cp.requests)
    assert not cp.ctx.scope.profile_dir.exists()


def test_typed_metadata_prefix_workspace_and_backward_parents_need_no_enrichment(cp):
    rows = install(cp)
    rows[1]['session'].update(parent_session_id='t-000', end_reason='compression')
    rows[0]['session']['end_reason'] = 'compression'
    rows[2]['session']['parent_session_id'] = 't-001'
    repo = AuroraSessions(cp.ctx)
    assert repo.resolve_id('t-002') == 't-002'
    assert repo.resolve_id('t-00') is None
    assert repo.sessions_in_workspace(['t-002'], '/work') == frozenset({'t-002'})
    observation = ListingObservation(cp.ctx)
    assert observation.rows['t-002']['source_row_order'] is None
    assert not hasattr(observation.cut, 'validate')
    assert list(observation.lineages())[-1] == ['t-000', 't-001', 't-002']
    assert all(path == listing_wire.METADATA_PATH for path, _ in cp.requests)
    from persistence.aurora.coordination_cp.session_identity import SessionIdentity
    identity = SessionIdentity(cp.ctx, 'missing-prefix-is-not-target')
    assert identity.conversation_root('t-002') == 't-000'
    assert identity.resume('t-002') == ('t-000', 't-001', 't-002')
    assert identity.tip('t-000') == 't-002'


@pytest.mark.parametrize('field,value', [
    ('end_reason', None), ('created_source', None), ('git_repo_root', None), ('session_key', None)])
def test_missing_predicate_is_not_defaulted(cp, field, value):
    rows = install(cp)
    del rows[0]['session'][field]
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).resolve_id('t-000')


@pytest.mark.parametrize('field,value', [('provenance','source_original'), ('exact_originals_available',True),
    ('representation','projected')])
def test_typed_label_mismatch_refuses(cp, field, value):
    rows = install(cp)
    rows[0][field] = value
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).resolve_id('t-000')


@pytest.mark.parametrize('field,value', [('source_row_order',1), ('model_config',{'secret':'body'}),
    ('model_config',{'_branched_from':None}), ('model_config_keys',['unused','unused']),
    ('legacy_lineage_markers',{'secret':True})])
def test_typed_projection_shape_refuses(cp, field, value):
    rows = install(cp)
    rows[0]['session'][field] = value
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).resolve_id('t-000')


def test_typed_is_never_exact_original_cut(cp):
    rows = install(cp)
    with pytest.raises(PersistenceError):
        OriginalObservation(rows[0])
    assert set(rows[0]['session']['model_config']) <= MARKERS


def test_typed_refusal_is_not_empty_success(cp):
    install(cp)
    cp.reply = (409, dict(detail=dict(reason='storage_unavailable')))
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).list_sessions(SessionQuery(), SessionWindow(limit=1))
    assert len(cp.requests) == 1


def test_typed_display_count_never_requires_original_catalog_or_transcripts(cp):
    rows = install(cp)
    rows[0]['session']['hidden'] = True  # Display totals, unlike list windows, include hidden.
    rows[1]['session']['archived'] = True
    rows[2]['session'].update(parent_session_id='t-000', source='subagent',
        model_config={'_delegate_from':'t-000'}, model_config_keys=['_delegate_from'])
    repo = AuroraSessions(cp.ctx)
    assert repo.count_sessions(SessionCountQuery(exclude_children=True)) == 1
    assert repo.count_sessions(SessionCountQuery(exclude_children=True,include_subagents=True)) == 2
    assert repo.count_sessions(SessionCountQuery(include_archived=True)) == 3
    assert all(path == listing_wire.METADATA_PATH for path,_ in cp.requests)


def test_mixed_display_count_keeps_original_and_typed_predicates(cp):
    rows = install(cp)
    original = cp.value['source']['transcript']['original']
    items = listing_wire.respond(listing_wire.METADATA_PATH,dict(after=None,limit=1000),original)['sessions']
    items.extend(rows)
    items.sort(key=lambda item: scalar(item['session']['id']) if item['representation']=='original' else item['session']['id'])
    def respond(path,body):
        assert path == listing_wire.METADATA_PATH
        return dict(version=2,sessions=copy.deepcopy(items),next_cursor=None)
    cp.respond=respond
    assert AuroraSessions(cp.ctx).count_sessions(SessionCountQuery(include_archived=True)) == 6
    assert len(cp.requests) == 1
