"""Owning-chat-only historical UNKNOWN ratification/activation. [daveey]

Module CLI only. Selection paths and event UIDs are lookup/data, never authority.
This writes permission events, never usage, lifecycle, spend or source native data.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import sqlite3
import time

from hermes_cli import kanban_usage_certificate as cert
from hermes_cli import kanban_usage_disposition_source as source
from hermes_cli import kanban_usage_selection as selection
from hermes_cli.kanban_selfwork_exception import Refused, TARGET, _home, _strict, original
from hermes_cli.kanban_selfwork_local_source import digest, encoded


def _authority(conn):
    from hermes_cli import kanban_comment_writer as writers
    from hermes_cli import kanban_scope_renewal_cli as roles
    from hermes_cli.kanban_scope_renewal import RenewalRefused
    gateway = _home(conn)
    try:
        writer = writers.cli_comment_writer()
        ancestry = writers.ancestry_environs()
        actor = roles.resolve_actor(conn, TARGET.owner_task, writer=writer, environs=ancestry,
                                    gateway=gateway, profile='default')
    except (RenewalRefused, writers.Inconclusive):
        raise Refused('historical_owning_chat_required') from None
    if actor.kind != 'agent' or actor.authority != 'chat' or roles.caller_identity(ancestry)[1]:
        raise Refused('historical_owning_chat_required')
    link = roles.owning_link(conn, TARGET.owner_task, gateway=gateway, profile='default', session=actor.session)
    if not link or not link.get('uid'):
        raise Refused('historical_ownership_link_unavailable')
    return dict(gateway=gateway, profile='default', session=actor.session, ownership_link_uid=link['uid'])


def _unrestricted(conn, tasks):
    from hermes_cli import kanban_containment_connections as containment
    from hermes_cli.kanban_refusal_receipt import restricted
    for task in tasks:
        if restricted(conn, task) or containment.held(conn, task):
            raise Refused('historical_independent_restriction')


@contextmanager
def _writer(conn):
    from hermes_cli import kanban_db as kb
    if conn.in_transaction:
        raise Refused('historical_source_lock_order')
    timeout = conn.execute('PRAGMA busy_timeout').fetchone()[0]
    try:
        conn.execute('PRAGMA busy_timeout=100')
        with kb.write_txn(conn, no_retry=True):
            yield
    except sqlite3.OperationalError:
        raise Refused('historical_board_writer_unavailable') from None
    finally:
        conn.execute(f'PRAGMA busy_timeout={int(timeout)}')


def _events(conn, task, kind):
    from hermes_cli import kanban_db_sync as sync
    local = str((sync.sync_state(conn) or {}).get('gateway_id') or '')
    return [(uid, raw, origin or local) for uid, raw, origin in conn.execute(
        'SELECT uid,payload,origin_gateway FROM task_events WHERE task_id=? AND kind=?', (task, kind))]


def _append(conn, task, kind, value):
    from hermes_cli import kanban_db as kb
    kb._append_event(conn, task, kind, value)
    # The event append seam returns None. This writer excludes any interleaving;
    # ancillary audit rows cannot substitute for this exact task/kind's newest row.
    row = conn.execute('SELECT uid FROM task_events WHERE task_id=? AND kind=? ORDER BY id DESC LIMIT 1',
                       (task, kind)).fetchone()
    if not row or not row[0]:
        raise Refused('historical_event_uid_unavailable')
    return row[0]


def _original():
    from hermes_cli.kanban_card_answer_runtime import Records
    return original(Records())


def ratify(conn, value):
    selected = selection.validate(value)
    if conn.in_transaction:
        raise Refused('historical_source_lock_order')
    _authority(conn)  # fail before network/source lookup for worker callers
    _original()  # enrolled original-request read; no network under either lock
    with source.reservation(selected) as proof, _writer(conn):
        actor = _authority(conn)
        _unrestricted(conn, [TARGET.owner_task, *selected['tasks']])
        cert.closed_rows(conn, selected)
        if int(time.time()) >= selection.EXPIRES:
            raise Refused('historical_policy_expired')
        native = proof['source']
        value = dict(version=1, authority_kind=selected['authority_kind'], request=selection.REQUEST,
                     intent_sha256=TARGET.intent_sha256, rejection_sha256=TARGET.rejection_sha256,
                     native=dict(operation_id=proof['operation']['operationId'], request_id=native['requestId'],
                                 revision=native['revision'], fingerprint=proof['receipt']['fingerprint'],
                                 install=native['install'], profile=native['profile'], session=native['session'],
                                 selection_binding=None if selected['authority_kind'] == 'historical_native_choice_v1'
                                 else selection.selected_digest(selected)),
                     source_binding_sha256=proof['binding_sha256'], proposal_sha256=selected['proposal_sha256'],
                     selected=selected, selected_sha256=selection.selected_digest(selected), ratifier=actor,
                     cutoff=selected['historical_cutoff'], expires_at=selection.EXPIRES)
        value['ratification_id'] = digest(value)
        cert.ratification(value)
        existing = []
        for uid, raw, origin in _events(conn, TARGET.owner_task, cert.RATIFIED):
            old = _strict(raw.encode())
            if old.get('ratification_id') == value['ratification_id']:
                if old != value or origin != actor['gateway']:
                    raise Refused('historical_ratification_conflict')
                existing.append(uid)
        if len(existing) > 1:
            raise Refused('historical_ratification_conflict')
        uid = existing[0] if existing else _append(conn, TARGET.owner_task, cert.RATIFIED, value)
        proof.validate_identity()
    return dict(applied=not existing, ratification_event_uid=uid, ratification_id=value['ratification_id'])


def _load(conn, uid, home):
    rows = [(event_uid, raw, origin) for event_uid, raw, origin in _events(conn, TARGET.owner_task, cert.RATIFIED)
            if event_uid == uid]
    if len(rows) != 1 or rows[0][2] != home:
        raise Refused('historical_ratification_unavailable')
    value = _strict(rows[0][1].encode())
    cert.ratification(value)
    return value


def activate(conn, ratification_event_uid):
    from hermes_cli.kanban_usage_native_source import Withdrawn
    try:
        return _activate(conn, ratification_event_uid)
    except Withdrawn as exc:
        # Recovery is a read-only, consistent committed-event snapshot. Native
        # withdrawal never permits finishing an interrupted activation.
        conn.execute('BEGIN')
        try:
            actor = _authority(conn)
            value = _load(conn, ratification_event_uid, actor['gateway'])
            if value['source_binding_sha256'] != exc.binding_sha256 or actor != value['ratifier']:
                raise Refused('historical_ratification_source_changed') from None
            committed = _committed(conn, value, ratification_event_uid, actor, int(time.time()))
            if committed is None:
                raise Refused('native_request_revision_changed') from None
            return dict(committed, status='already_committed_authority_now_withdrawn', admission_authority=False)
        finally:
            conn.rollback()


def _committed(conn, value, ratification_event_uid, actor, now):
    selected = cert.ratification(value)
    policy = digest(dict(ratification_id=value['ratification_id'], selected_sha256=value['selected_sha256'],
                         expires_at=selection.EXPIRES))
    existing = {}
    for task in selected['tasks']:
        for uid, raw, origin in _events(conn, task, cert.ACTIVATED):
            old = _strict(raw.encode())
            if old.get('certificate', {}).get('authority_kind') != value['authority_kind']:
                continue
            cert.activation(old, task, origin, actor['gateway'], now)
            if (old.get('policy_id') != policy or task in existing or old['certificate'] != value
                    or old['ratification_event_uid'] != ratification_event_uid):
                raise Refused('historical_activation_conflict')
            existing[task] = uid
    audits = [(uid, _strict(raw.encode()), origin) for uid, raw, origin in _events(conn, TARGET.owner_task, cert.AUDIT)
              if _strict(raw.encode()).get('policy_id') == policy]
    if not existing and not audits:
        return None
    expected = dict(version=1, certificate=value, ratification_event_uid=ratification_event_uid,
                    policy_id=policy, event_uids=existing, expires_at=selection.EXPIRES)
    if (set(existing) != set(selected['tasks']) or len(audits) != 1
            or audits[0][2] != actor['gateway'] or audits[0][1] != expected):
        raise Refused('historical_activation_incomplete')
    return dict(applied=False, policy_id=policy, event_uids=existing, audit_uid=audits[0][0])


def _activate(conn, ratification_event_uid):
    if conn.in_transaction:
        raise Refused('historical_source_lock_order')
    actor = _authority(conn)
    frozen = _load(conn, ratification_event_uid, actor['gateway'])
    _original()
    with source.reservation(frozen['selected']) as proof, _writer(conn):
        actor = _authority(conn)
        value = _load(conn, ratification_event_uid, actor['gateway'])
        if value != frozen or value['source_binding_sha256'] != proof['binding_sha256']:
            raise Refused('historical_ratification_source_changed')
        if actor != value['ratifier']:
            raise Refused('historical_ratifier_changed')
        selected = cert.ratification(value)
        _unrestricted(conn, [TARGET.owner_task, *selected['tasks']])
        cert.closed_rows(conn, selected)
        now = int(time.time())
        policy = digest(dict(ratification_id=value['ratification_id'], selected_sha256=value['selected_sha256'],
                             expires_at=selection.EXPIRES))
        outputs = {}
        committed = _committed(conn, value, ratification_event_uid, actor, now)
        if committed is not None:
            proof.validate_identity()
            return committed
        if now >= selection.EXPIRES:
            raise Refused('historical_policy_expired')
        for task, entries in selected['tasks'].items():
            event = dict(version=1, certificate=value, ratification_event_uid=ratification_event_uid,
                         target_task=task, target_subset_sha256=digest(entries), policy_id=policy,
                         activation_group_id=policy, activated_at=now, expires_at=selection.EXPIRES)
            cert.activation(event, task, actor['gateway'], actor['gateway'], now)
            outputs[task] = _append(conn, task, cert.ACTIVATED, event)
        audit = dict(version=1, certificate=value, ratification_event_uid=ratification_event_uid,
                     policy_id=policy, event_uids=outputs, expires_at=selection.EXPIRES)
        audit_uid = _append(conn, TARGET.owner_task, cert.AUDIT, audit)
        proof.validate_identity()
    return dict(applied=True, policy_id=policy, event_uids=outputs, audit_uid=audit_uid)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    ratifiers = {'ratify': 'historical_native_choice_v1',
                 'ratify-amendment': 'amendment_native_choice_v1',
                 'ratify-modern-amendment': 'modern_failed_native_choice_v1'}
    preparers = {'prepare-amendment': 'amendment_native_choice_v1',
                 'prepare-modern-amendment': 'modern_failed_native_choice_v1'}
    for name in ratifiers:
        commands.add_parser(name).add_argument('selection')
    commands.add_parser('activate').add_argument('ratification_event_uid')
    for name in preparers:
        prepare = commands.add_parser(name)
        prepare.add_argument('candidate')
        prepare.add_argument('selection')
    commands.add_parser('status')
    args = parser.parse_args(argv)
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    try:
        expected = {**ratifiers, **preparers}
        if args.command in expected:
            selected = selection.validate(selection.decode(Path(args.selection).read_bytes()))
            if selected['authority_kind'] != expected[args.command]:
                raise Refused('historical_command_authority_mismatch')
            if args.command in preparers:
                import hashlib
                if hashlib.sha256(Path(args.candidate).read_bytes()).hexdigest() != selected['proposal_sha256']:
                    raise Refused('candidate_integrity')
                print(encoded(dict(proposal=source.proposal(selected), native_scope=source.ask_scope(selected),
                                   native_choices=source._CHOICES, active=False)))
                return 0
        from hermes_cli.kanban_db_connect import connect_closing
        with connect_closing() as conn:
            if args.command == 'activate':
                result = activate(conn, args.ratification_event_uid)
            elif args.command == 'status':
                # Target certificates are never appended to the coordinator.
                # Its atomic audit carries the exact target/event readback map;
                # returning owner-task ACTIVATED rows would always look empty.
                result = dict(ratifications=[r[0] for r in _events(conn, TARGET.owner_task, cert.RATIFIED)],
                              activation_audits=[dict(audit_event_uid=uid, origin_gateway=origin,
                                                     recorded=_strict(raw.encode()))
                                                 for uid, raw, origin in _events(conn, TARGET.owner_task, cert.AUDIT)],
                              admission_authority=False)
            else:
                result = ratify(conn, selected)
        print(encoded(result))
        return 0
    except (Refused, OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps(dict(ok=False, reason=str(exc))))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
