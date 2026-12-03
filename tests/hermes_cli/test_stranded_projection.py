"""Preserved pure administrative projector controls; no legacy Board readers."""
from __future__ import annotations
import pytest
from hermes_cli.stranded.projection import project

OFFER = {'task': 't_x', 'episode': 'stop-1'}

@pytest.mark.parametrize('value,expected', [
    (None, None), (True, None), (False, None), ('1', None), ([], None),
    (float('nan'), None), (float('inf'), None), (-1, None), (0, None),
    (1, 1), (1.9, 1),
])
def test_positive_time_rejects_nonfinite_and_nonnumeric_values(value, expected):
    from hermes_cli.stranded.projection import positive_time
    assert positive_time(value) == expected


@pytest.mark.parametrize('value,kind,refs', [
    (None, 'unavailable', []), ('', 'unavailable', []), ('  ', 'unavailable', []),
    (17, 'unavailable', []), ('default', 'assignee', ['default']),
])
def test_reducer_owner_requires_nonblank_recorded_profile(value, kind, refs):
    from hermes_cli.stranded.projection import owner
    assert owner(value) == {'kind': kind, 'refs': refs}


@pytest.mark.parametrize('wake,awaiting,probe,action,violation,trigger', [
    (None, {}, None, 'repair_lifecycle_contract', 'scheduled_wake_missing', 'Repair the missing'),
    (1000, {}, None, 'repair_lifecycle_contract', 'recovery_trigger_missing', 'Repair the missing'),
    (1000, {'kind': 'clock'}, None, 'wait_for_named_producer', None, 'Recorded clock reaches 1000'),
    (1000, {'kind': 'ci', 'ref': 'run-17'}, None, 'wait_for_named_producer', None, 'Recorded ci producer run-17'),
    (1000, {'kind': 'external', 'why': 'Vendor reply'}, None, 'wait_for_named_producer', None, 'Vendor reply'),
    (1000, {}, 'probe-ready', 'wait_for_named_producer', None, 'Recorded condition probe succeeds: probe-ready'),
])
def test_reducer_schedule_trigger_and_clock_boundaries(wake, awaiting, probe, action, violation, trigger):
    facts = {'task': {'id': 'scheduled-fixture', 'status': 'scheduled', 'assignee': 'default'},
             'wake_at': wake, 'awaiting': awaiting, 'probe': probe}
    row = project(facts, now=1000)
    assert row['action'] == action
    assert trigger in row['blocker']['trigger']
    expected = 'waiting reason unavailable' if awaiting.get('kind') == 'clock' else awaiting.get('why') or row['blocker']['trigger']
    assert row['blocker']['prerequisite'] == (
        'Named finite producer and recovery condition' if violation else expected)
    assert ('scheduled_wake_missing' in row['violations']) == (violation == 'scheduled_wake_missing')
    assert ('recovery_trigger_missing' in row['violations']) == (violation is not None)
    assert row['escalation']['at'] == (1600 if wake else None)
    if wake:
        assert 'scheduled_wake_overdue' not in project(facts, now=1600)['violations']
        assert 'scheduled_wake_overdue' in project(facts, now=1601)['violations']


@pytest.mark.parametrize('evidence', [None, 'not-a-list', ['kept'], ['kept', 'kept'], [17]])
def test_reducer_retained_evidence_requires_string_list(evidence):
    facts = {'task': {'id': 'held-fixture', 'status': 'triage', 'assignee': 'default'},
             'source_refs': ['source'], 'stop': {'cause': 'scope_stopped'},
             'next_action': {'blocker': {'evidence': evidence}}}
    row = project(facts, now=100)
    expected = ['source', 'kept'] if isinstance(evidence, list) and evidence and isinstance(evidence[0], str) else ['source']
    assert row['blocker']['evidence'] == expected


@pytest.mark.parametrize('field,value', [
    ('prerequisite', None), ('prerequisite', 17), ('prerequisite', ''), ('prerequisite', '  '),
    ('trigger', None), ('trigger', 17), ('trigger', ''), ('trigger', '  '),
    ('instruction', None), ('instruction', 17), ('instruction', ''), ('instruction', '  '),
    ('release', None), ('release', 17), ('release', {}),
    ('release', {'condition': None}), ('release', {'condition': 17}),
    ('release', {'condition': ''}), ('release', {'condition': '  '}),
])
def test_decision_invalid_optional_fields_keep_safe_fallback(field, value):
    contract = {'blocker': {'prerequisite': 'Actual prerequisite', 'trigger': 'Actual trigger'}}
    if field in ('prerequisite', 'trigger'):
        contract['blocker'][field] = value
    else:
        contract[field] = value
    row = project({'task': {'id': 'r', 'status': 'triage', 'assignee': 'default'},
                   'deadline_at': 2000, 'stop': {'cause': 'scope_stopped'},
                   'next_action': contract}, now=1000)
    if field == 'prerequisite':
        assert row['blocker']['prerequisite'] == 'scope_stopped'
    elif field == 'trigger':
        expected = 'Actual prerequisite' if not value else 'Administrative owner records a scoped decision; comments, timers and notices do not release work'
        assert row['blocker']['trigger'] == expected
    elif field == 'instruction':
        assert row['instruction'] == 'Actual trigger'
    else:
        assert row['release']['condition'] == 'Existing authenticated lifecycle policy'
    assert row['release']['authority'] == 'unavailable'


def test_prerequisite_alone_is_the_recorded_trigger_and_valid_release_is_display_only():
    row = project({'task': {'id': 'r', 'status': 'triage', 'assignee': 'default'},
                   'deadline_at': 2000, 'stop': {'cause': 'scope_stopped'},
                   'next_action': {'blocker': {'prerequisite': 'Recorded prerequisite'},
                                   'release': {'condition': 'Recorded condition'}}}, now=1000)
    assert row['blocker']['trigger'] == row['instruction'] == 'Recorded prerequisite'
    assert row['release'] == {'authority': 'unavailable', 'condition': 'Recorded condition'}


def test_releasable_scope_stop_names_its_release_even_under_an_impossible_recorded_gate():
    """2026-11-24: runs recorded "authenticated policy-owner permission ... no installed principal can issue a
    grant" and the row said authority 'unavailable', so the owning chat refused `release` for a day. A stop
    `hermes kanban release` would act on names the verb; the recorded text is only a note."""
    gate = 'Authenticated policy-owner permission for the exact request identity; generic user confirmation does not release'
    for cause in ('scope_stopped', 'capability_unavailable', 'decision_pending', 'spend_budget'):
        row = project({'task': {'id': 't_x', 'status': 'triage', 'assignee': 'default'}, 'deadline_at': 2000,
                       'stop': {'cause': cause}, 'release_offer': OFFER,
                       'next_action': {'release': {'condition': gate}}}, now=1000)
        assert row['release']['authority'] == 'kanban_release'
        assert row['release']['condition'].startswith("A human operator, the card's owning chat or a delegate chat "
                                                      'runs `hermes kanban release t_x`')
        assert row['release']['condition'].endswith('Recorded note: ' + gate)


@pytest.mark.parametrize('stop,containment,offer', [
    ({'cause': 'safety_refusal'}, None, OFFER),          # safety wins even if an offer were computed
    ({'cause': 'scope_stopped'}, {'episode': 'held'}, OFFER),  # containment hold
    ({'cause': 'scope_stopped'}, None, None),            # not held / receipt-only: release would refuse not_held
])
def test_stops_release_would_refuse_keep_release_unavailable(stop, containment, offer):
    row = project({'task': {'id': 't_x', 'status': 'triage', 'assignee': 'default'}, 'deadline_at': 2000,
                   'stop': stop, 'containment': containment, 'release_offer': offer,
                   'next_action': {'release': {'condition': 'Nominated authority run lifts it'}}}, now=1000)
    assert row['release'] == {'authority': 'unavailable', 'condition': 'Nominated authority run lifts it'}




def test_offer_for_another_card_does_not_name_this_one():
    """A decision card resolves to its root: the row never names a verb that would act on a different card."""
    row = project({'task': {'id': 't_decision', 'status': 'triage', 'assignee': 'default'}, 'deadline_at': 2000,
                   'stop': {'cause': 'scope_stopped'}, 'release_offer': OFFER}, now=1000)
    assert row['release']['authority'] == 'unavailable'




def test_restricted_parents_downgrade_a_named_release_and_say_why():
    row = project({'task': {'id': 't_x', 'status': 'triage', 'assignee': 'default'}, 'deadline_at': 2000,
                   'stop': {'cause': 'scope_stopped'}, 'release_offer': OFFER,
                   'dependencies': [{'task_id': 'p', 'status': 'triage', 'restricted': True, 'evidence_state': 'known',
                                     'trigger': 'p released'}]}, now=1000)
    assert row['release']['authority'] == 'unavailable'
    assert row['release']['condition'].startswith('Every parent is restricted')


@pytest.mark.parametrize('administrative_owner,unknown', [
    ({'kind': 'task', 'refs': ['carrier']}, False),
    ({'kind': 'task', 'refs': []}, True),
    ({'kind': 'unknown', 'refs': ['carrier']}, True),
])
@pytest.mark.parametrize('source_unknown', [False, True])
def test_known_carrier_deadline_does_not_mask_source_or_owner_uncertainty(administrative_owner, unknown, source_unknown):
    row = project({'task': {'id': 'r', 'status': 'triage', 'assignee': 'default'},
                   'deadline_at': 2000, 'administrative_owner': administrative_owner,
                   'unknown': source_unknown}, now=1000)
    assert row['evidence_state'] == ('unknown' if unknown or source_unknown else 'known')
    assert row['escalation']['state'] == 'pending'
    assert 'escalation_deadline_missing' not in row['violations']


@pytest.mark.parametrize('source_at,created,expected', [(200, 100, 200), (None, 100, 100), (None, None, None)])
def test_first_observation_is_recorded_source_then_creation_only(source_at, created, expected):
    row = project({'task': {'id': 'r', 'status': 'triage', 'assignee': 'default', 'created_at': created},
                   'source_at': source_at, 'deadline_at': 2000}, now=1000)
    assert row['first_observed'] == expected
    assert row['escalation']['at'] == 2000


@pytest.mark.parametrize('status', ['triage', 'scheduled'])
@pytest.mark.parametrize('now', [999, 1000, 1001])
def test_escalation_requires_blocker_and_recorded_deadline_inclusive(status, now):
    facts = {'task': {'id': 'r', 'status': status, 'assignee': 'default'}, 'deadline_at': 1000}
    row = project(facts, now=now)
    assert ('escalation_overdue' in row['violations']) == (status == 'scheduled' and now >= 1000)


@pytest.mark.parametrize('status', ['triage', 'scheduled'])
def test_wake_deadline_extension_is_scheduled_only(status):
    facts = {'task': {'id': 'r', 'status': status, 'assignee': 'default'},
             'wake_at': 1000, 'awaiting': {'kind': 'clock'}}
    row = project(facts, now=1000)
    assert row['escalation']['at'] == (1600 if status == 'scheduled' else None)


def test_pending_command_identity_is_material_and_delivery_state_is_not():
    facts = {'task': {'id': 'r', 'status': 'triage', 'assignee': 'default'},
             'pending_command': {'request_uid': 'one', 'request_sha256': 'hash', 'run_uid': 'run', 'operation_kind': 'stop'}}
    before = project(facts, now=1000)
    facts['pending_command']['delivery'] = 'confirmed'
    assert project(facts, now=1000)['contract_key'] == before['contract_key']
    facts['pending_command']['request_uid'] = 'two'
    assert project(facts, now=1000)['contract_key'] != before['contract_key']


@pytest.mark.parametrize('unknown', [False, True])
@pytest.mark.parametrize('status', ['done', 'archived'])
def test_terminal_unknown_evidence_is_preserved_without_open_action(unknown, status):
    row = project({'task': {'id': 'r', 'status': status}, 'unknown': unknown}, now=1000)
    assert row['evidence_state'] == ('unknown' if unknown else 'known')
    assert row['action'] == 'no_open_action'
    assert row['release']['authority'] == row['escalation']['state'] == 'not_applicable'
