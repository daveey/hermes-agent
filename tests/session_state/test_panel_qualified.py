"""Owner-qualified closure adaptation never collapses same-ID cards. [daveey]"""
from copy import deepcopy

import pytest

from hermes_session_state_panel_helpers import owned_card, wait_parents, wait_target


@pytest.mark.parametrize('coordinate,value', [('gateway', 'remote'), ('profile', 'other'), ('board', 'other')])
def test_named_wait_requires_unambiguous_owner(coordinate, value):
    root = dict(id='t_abc', gateway='local', profile='default', board='default', status='scheduled',
                wait={'waiting_on': 'card t_def'})
    first = dict(id='t_def', gateway='local', profile='default', board='default', title='First', status='blocked')
    second = {**first, coordinate: value, 'title': 'Second'}
    detail = {'qualified_parents': [first, second], 'link_tasks': [first, second]}
    bundle = {'qualified_cards': True, 'gateway': 'local', 'profile': 'default', 'cards': {}}
    assert wait_target(root, bundle, detail) is None
    assert wait_target({**root, 'upstream': second}, bundle, detail) == second
    assert wait_target(root, bundle, {'qualified_parents': [second], 'link_tasks': [second]}) == second
    # Contradictory explicit coordinates must not fall back to the only hydrated ID.
    foreign = {**root, 'upstream': {**second, coordinate: 'missing'}}
    assert wait_target(foreign, bundle, detail) is None


def test_qualified_diagnostics_use_the_same_owned_hydration():
    from hermes_session_state_panel import reduce_panel

    row = dict(id='t_abc', title='Local work', gateway='local', profile='default', board='default', status='scheduled')
    actionability = dict(version=1, task_id='t_abc', status='scheduled', evidence_state='known',
                         owner={'kind': 'agent', 'refs': ['worker']}, escalation={'at': None},
                         action='wait', instruction='Wait for the local producer', contract_key='contract',
                         violations=[], source_refs=[])
    record = {'detail': {'source': 'live', 'task': row, 'actionability': actionability}}
    bundle = {'gateway': 'local', 'profile': 'default', 'qualified_cards': True, 'tasks': [row],
              'cards': {'local:default:default:t_abc': record}}
    result = reduce_panel(bundle, now=1000)
    view = result['sections']['waiting'][0]
    assert view['actionability'] == actionability
    assert any('Wait for the local producer' in line for line in view['details'])
    # A bare-ID record cannot lend its diagnosis to a missing qualified owner.
    bundle['cards'] = {'t_abc': record}
    result = reduce_panel(bundle, now=1000)
    assert result['sections']['waiting'][0]['actionability']['evidence_state'] == 'unknown'


def test_qualified_hydration_does_not_borrow_same_id():
    local = dict(id='t_abc', gateway='local', profile='default', board='default')
    remote = {**local, 'gateway': 'remote'}
    bundle = {'gateway': 'local', 'profile': 'default', 'qualified_cards': True,
              'cards': {
                  'local:default:default:t_abc': {'detail': {'task': {**local, 'title': 'Local'}}},
                  'remote:default:default:t_abc': {'detail': {'task': {**remote, 'title': 'Remote'}}},
                  't_abc': {'detail': {'task': {**local, 'title': 'Forbidden fallback'}}},
              }}
    before = deepcopy(bundle)
    assert owned_card(local, bundle)['detail']['task']['title'] == 'Local'
    assert owned_card(remote, bundle)['detail']['task']['title'] == 'Remote'
    assert owned_card({**local, 'gateway': 'missing'}, bundle) == {}
    assert bundle == before


def test_qualified_parent_edges_keep_both_owners_and_primary_clock():
    root = dict(id='t_abc', gateway='local', profile='default', board='default', status='todo')
    parents = [dict(id='t_def', gateway=g, profile='default', board='default',
                    title=g, status='blocked') for g in ('local', 'remote')]
    bundle = {'gateway': 'local', 'profile': 'default', 'qualified_cards': True,
              'cards': {'local:default:default:t_abc': {'detail': {'task': root,
                        'qualified_parents': parents}}}}
    assert [p['gateway'] for p in wait_parents(root, bundle)] == ['local', 'remote']
    clock = {**root, 'wait': {'waiting_on': 'the clock until 2030-01-01'}}
    assert wait_parents(clock, bundle) == []
    assert wait_parents(clock, bundle, primary=False) == parents


def test_graph_bundle_reduces_duplicate_ids_without_mutation():
    from hermes_session_state_panel import reduce_panel
    from hermes_session_state_panel_inputs import panel_bundle

    rows = {g + '/default/t_abc': dict(id='t_abc', gateway=g, title=g, status='scheduled',
                                     linked=True, wait={'waiting_on': 'deploy release',
                                                       'wait_kind': 'deploy', 'wait_state': 'external_unknown'})
            for g in ('local', 'remote')}
    inputs = {'tip': 'chat', 'parts': {'identity': {'gateway': 'local', 'profile': 'default'}},
              'dependency_graph': {'rows': rows, 'parents': {}, 'episodes': {}}}
    before = deepcopy(inputs)
    bundle = panel_bundle(inputs, now=1000)
    model = reduce_panel(bundle, now=1000, wire=True)
    views = [v for values in model['sections'].values() for v in values]
    assert {v['title'] for v in views} == {'local', 'remote'}
    assert len({v['key'] for v in views}) == 2
    assert inputs == before
    assert all(owned_card(v, bundle)['detail']['task']['title'] == v['title'] for v in views)
