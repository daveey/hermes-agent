"""Validate portable historical permission without changing accounting truth. [daveey]"""
from __future__ import annotations

import re
from hermes_cli.kanban_selfwork_exception import Refused, TARGET
from hermes_cli.kanban_selfwork_local_source import digest
from hermes_cli import kanban_usage_selection as selection

RATIFIED = 'usage_unknown_manifest_ratified'
ACTIVATED = 'usage_unknown_disposition_activated'
AUDIT = 'usage_unknown_activation_audit'
_SHA = re.compile(r'[0-9a-f]{64}')


def _text(value):
    return isinstance(value, str) and bool(value) and len(value) <= 2048


def _sha(value):
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


def ratification(value):
    fields = {'version', 'authority_kind', 'request', 'intent_sha256', 'rejection_sha256',
              'native', 'source_binding_sha256', 'proposal_sha256', 'selected', 'selected_sha256',
              'ratifier', 'cutoff', 'expires_at', 'ratification_id'}
    if not isinstance(value, dict) or set(value) != fields:
        raise Refused('historical_certificate_shape')
    selected = selection.validate(value['selected'])
    if (type(value['version']) is not int or value['version'] != 1
            or value['authority_kind'] != selected['authority_kind'] or value['request'] != selection.REQUEST
            or value['intent_sha256'] != TARGET.intent_sha256 or value['rejection_sha256'] != TARGET.rejection_sha256
            or value['proposal_sha256'] != selected['proposal_sha256']
            or value['selected_sha256'] != selection.selected_digest(selected)
            or type(value['cutoff']) is not int or value['cutoff'] != selected['historical_cutoff']
            or type(value['expires_at']) is not int or value['expires_at'] != selection.EXPIRES
            or not _sha(value['source_binding_sha256'])):
        raise Refused('historical_certificate_identity')
    actor = value['ratifier']
    if (not isinstance(actor, dict) or set(actor) != {'gateway', 'profile', 'session', 'ownership_link_uid'}
            or not all(_text(v) for v in actor.values()) or actor['profile'] != 'default'):
        raise Refused('historical_certificate_ratifier')
    native = value['native']
    if (not isinstance(native, dict) or set(native) != {'operation_id', 'request_id', 'revision', 'fingerprint',
                                                       'install', 'profile', 'session', 'selection_binding'}
            or not all(_text(native[k]) for k in ('operation_id', 'request_id', 'install', 'session'))
            or type(native['revision']) is not int or native['revision'] < 1 or native['profile'] != 'default'
            or not _sha(native['fingerprint'])):
        raise Refused('historical_certificate_native')
    base = selected['authority_kind'] == 'historical_native_choice_v1'
    expected = None if base else selection.selected_digest(selected)
    if (native['selection_binding'] != expected
            or base and native['operation_id'] != selection.DECISION
            or not base and native['operation_id'] == selection.DECISION):
        raise Refused('historical_certificate_native_binding')
    if value['ratification_id'] != digest({k: v for k, v in value.items() if k != 'ratification_id'}):
        raise Refused('historical_certificate_digest')
    return selected


def activation(value, task, origin, home, now):
    fields = {'version', 'certificate', 'ratification_event_uid', 'target_task', 'target_subset_sha256',
              'policy_id', 'activation_group_id', 'activated_at', 'expires_at'}
    if not isinstance(value, dict) or set(value) != fields or type(value['version']) is not int or value['version'] != 1:
        raise Refused('historical_activation_shape')
    selected = ratification(value['certificate'])
    if (not home or origin != home or value['certificate']['ratifier']['gateway'] != home
            or value['target_task'] != task or task not in selected['tasks']
            or not _text(value['ratification_event_uid'])
            or value['target_subset_sha256'] != digest(selected['tasks'][task])
            or type(value['activated_at']) is not int or value['activated_at'] > now
            or type(value['expires_at']) is not int or value['expires_at'] != selection.EXPIRES
            or not value['activated_at'] < value['expires_at'] or now >= value['expires_at']):
        raise Refused('historical_activation_identity')
    policy = digest(dict(ratification_id=value['certificate']['ratification_id'],
                         selected_sha256=selection.selected_digest(selected), expires_at=selection.EXPIRES))
    if value['policy_id'] != policy or value['activation_group_id'] != policy:
        raise Refused('historical_activation_digest')
    return selected['tasks'][task]


def closed_rows(conn, selected, *, target=None):
    """Immutable UID resolution on THIS store only; never a foreign numeric ID."""
    resolved = {}
    for task, entries in selected['tasks'].items():
        if target is not None and task != target:
            continue
        rows = {}
        for entry in entries:
            found = conn.execute('SELECT id,task_id,started_at,ended_at,status,outcome FROM task_runs WHERE uid=?',
                                 (entry['run_uid'],)).fetchall()
            if len(found) != 1:
                raise Refused('activation_target_history_unavailable')
            rid, owner, start, end, status, outcome = found[0]
            if (owner != task or type(start) is not int or type(end) is not int or not 0 < start <= end
                    or end > selected['historical_cutoff'] or status == 'running' or outcome == 'pending_sync'):
                raise Refused('historical_run_identity_or_closure')
            if 'source_result_event_uid' in entry:
                from hermes_cli import kanban_db_sync as sync
                source = conn.execute('SELECT task_id,run_id,kind,origin_gateway FROM task_events WHERE uid=?',
                                      (entry['source_result_event_uid'],)).fetchall()
                local = str((sync.sync_state(conn) or {}).get('gateway_id') or '')
                if (len(source) != 1 or source[0][0] != task or source[0][1] != rid
                        or source[0][2] != 'worker_result'
                        or (source[0][3] or local) != entry['original_source_gateway']):
                    raise Refused('historical_original_source_result_unavailable')
            rows[entry['run_uid']] = rid
        resolved[task] = rows
    return resolved
