"""Trusted local courier -> authenticated canonical Aurora card publication.

This adapter never opens a board/replica SQLite file. Owner acceptance does not
claim origin delivery or fabricate an origin receipt. The server credential is
bound to one explicit gateway/profile/board route.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

from agent.delegation_context import is_delegated_child_context, is_delegated_child_process_context
from agent.secret_scope import get_secret_str
from hermes_cli.profiles import get_active_profile_name
from hermes_cli.control_plane import ControlPlaneError

_NAME = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}')
_CREATE_FIELDS = frozenset({'title', 'body', 'assignee', 'priority', 'lane', 'tenant', 'skills',
                            'required_capabilities', 'max_runtime_seconds', 'max_runs',
                            'max_comments', 'max_budget_usd', 'max_tokens', 'session_id', 'board',
                            'idempotency_key', 'goal_mode', 'goal_max_turns', 'max_retries',
                            'requires', 'runs_on', 'initial_status', 'human_request'})


def _name(value):
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False).encode()).hexdigest()


def receive(request, client, *, action, profile, publisher_token):
    """The immutable authenticated courier envelope is a local trusted input.

    The CP publication credential, not envelope metadata, authorizes its owner.
    Unknown create options and unsupported self-work provenance fail before I/O.
    """
    if is_delegated_child_context() or is_delegated_child_process_context():
        raise ValueError('origin_delegated_mutation_forbidden')
    if not publisher_token:
        raise ValueError('origin_publisher_credential_required')
    if not isinstance(request, dict) or not isinstance(request.get('args'), dict):
        raise ValueError('origin_request_invalid')
    adopting = action == 'origin-adopt'
    expected_action = 'origin-adopt' if adopting else 'create'
    key = request.get('key')
    parts = key.split('/') if isinstance(key, str) else []
    if (request.get('coll') != 'tasks' or request.get('action') != expected_action
            or len(parts) != (3 if adopting else 2) or not all(_name(p) for p in parts)
            or parts[0] != profile or profile == 'custom' or not _name(request.get('to_gw'))
            or not _name(request.get('id')) or request.get('base_version') is not None):
        raise ValueError('origin_route_mismatch')
    origin = request['args'].get('origin')
    if (not isinstance(origin, dict) or set(origin) != {'gateway', 'profile', 'session'}
            or not all(_name(v) for v in origin.values())
            or request.get('from') != 'gw:' + origin['gateway']):
        raise ValueError('origin_route_mismatch')
    expected_args = {'origin'} if adopting else {'origin', 'create'}
    if set(request['args']) != expected_args:
        raise ValueError('origin_request_invalid')
    publication = {'gateway': request['to_gw'], 'profile': profile, 'board': parts[1],
                   'binding_id': 'oc-' + _digest({'request_id': request['id'],
                       'gateway': request['to_gw'], 'profile': profile, 'board': parts[1]}),
                   'version': 1, 'origin': origin}
    # Bind the immutable envelope to idempotency, while a changed envelope with
    # the same route/request ID conflicts on its immutable binding identity.
    if adopting:
        card_id = parts[2]
        current = client.get_card(card_id)['card']
        result = client._request('POST', '/v1/cards/' + card_id + '/origin-bindings',
            body={'expected_version': current['version'], 'publication': publication},
            publisher_token=publisher_token)
    else:
        create = request['args']['create']
        if (not isinstance(create, dict) or set(create) - _CREATE_FIELDS
                or not isinstance(create.get('title'), str) or not create['title'].strip()
                or ('board' in create and create['board'] != parts[1])
                or ('session_id' in create and not _name(create['session_id']))):
            raise ValueError('origin_create_options_invalid')
        payload = {k: v for k, v in create.items() if k not in {'board', 'session_id'}}
        session = create.get('session_id')
        if session == 'kanban-placement':
            # The BB mapping deliberately supplies a placement placeholder,
            # never a real chat. Bind only its explicit same-owner origin.
            if origin['gateway'] != publication['gateway'] or origin['profile'] != profile:
                raise ValueError('origin_placement_owner_mismatch')
            session = origin['session']
        if session is not None:
            payload['owning_session_id'] = session
        # reqView includes mutable claim/retry state. Only the saved immutable
        # envelope identifies a courier request, including base_version presence.
        immutable = {k: request[k] for k in ('id', 'from', 'to_gw', 'coll', 'key',
                     'action', 'args', 'base_version') if k in request}
        if 'idempotency_key' in create:
            payload['courier_request_hash'] = _digest(immutable)
        else:
            # Preserve the old writer's wire shape and hash for upgrade replay.
            # The fallback key already binds the complete immutable request.
            payload['idempotency_key'] = 'origin:' + _digest(immutable)
        payload.update(created_by='origin-courier', human_approved=False, publication=publication)
        try:
            result = client._request('POST', '/v1/cards', body=payload, publisher_token=publisher_token)
        except ControlPlaneError as exc:
            if exc.status != 409 or 'idempotency_key' in create:
                raise
            # Old writers hashed the full claim. Only CP can prove that exact
            # historical acceptance and durably bind its immutable replay alias.
            # Never guess an old key, alter the binding, or open a local ledger.
            result = client._request('POST', '/v1/cards/origin-replay',
                body={'request': request}, publisher_token=publisher_token)
    card = result['card']
    marker = {k: publication[k] for k in ('binding_id', 'version', 'origin')}
    marker.update(owner={k: card[k] for k in ('gateway', 'profile', 'board')},
                  task_record_key=card['task_record_key'])
    marker['owner']['task_id'] = card['id']
    if marker not in card.get('origin_bindings', []):
        raise ValueError('origin_authoritative_binding_missing')
    return {'status': 'accepted', 'code': 'origin_owner_accepted',
            'created': not adopting, 'adopted': adopting, 'task_id': card['id'],
            'handoff_complete': False,
            'origin_creation': {'request_id': request['id'], 'binding': marker,
                                'child_request_id': 'ob-' + _digest(marker)}}


def command(args, client, as_json):
    del as_json
    try:
        raw = sys.stdin.read() if args.request_file == '-' else Path(args.request_file).read_text(encoding='utf-8-sig')
        result = receive(json.loads(raw), client, action=args.kanban_action,
                         profile=get_active_profile_name(),
                         publisher_token=get_secret_str('HERMES_CP_CARD_PUBLISHER_TOKEN'))
    except ControlPlaneError as exc:
        detail = exc.detail.get('detail') if isinstance(exc.detail, dict) else None
        history_unknown = isinstance(detail, dict) and detail.get('code') == 'publication_historical_replay_unproven'
        result = {'status': 'rejected' if not history_unknown and exc.status is not None and 400 <= exc.status < 500 else 'pending',
                  'code': 'origin_owner_unavailable', 'handoff_complete': False}
    except (ValueError, KeyError, TypeError, OSError):
        result = {'status': 'rejected', 'code': 'origin_request_invalid', 'handoff_complete': False}
    print(json.dumps(result))
    return 0 if result.get('status') == 'accepted' else 1
