"""Origin courier receiver: only canonical CP acceptance can produce a receipt."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from agent.delegation_context import is_delegated_child_context, is_delegated_child_process_context
from agent.secret_scope import get_secret_str
from hermes_cli.control_plane import ControlPlaneError
from hermes_cli.profiles import get_active_profile_name
from hermes_cli.aurora_origin.owner import _digest, _name


def _binding(request, profile):
    if not isinstance(request, dict) or not isinstance(request.get('args'), dict):
        raise ValueError('origin_request_invalid')
    binding = request['args'].get('binding')
    if (set(request['args']) != {'binding'} or not isinstance(binding, dict)
            or set(binding) != {'binding_id', 'version', 'origin', 'owner',
                                'task_record_key', 'publication_version'}):
        raise ValueError('origin_binding_invalid')
    owner, origin = binding.get('owner'), binding.get('origin')
    if (not isinstance(owner, dict) or set(owner) != {'gateway', 'profile', 'board', 'task_id'}
            or not isinstance(origin, dict) or set(origin) != {'gateway', 'profile', 'session'}
            or not all(_name(v) for v in (*owner.values(), *origin.values()))
            or not _name(binding.get('binding_id'))
            or type(binding.get('version')) is not int or binding['version'] < 1
            or type(binding.get('publication_version')) is not int or binding['publication_version'] < 1):
        raise ValueError('origin_binding_invalid')
    if (profile == 'custom' or origin['profile'] != profile
            or not _name(request.get('id')) or request.get('coll') != 'sessions'
            or request.get('action') != 'origin-bind' or request.get('base_version') is not None
            or request.get('key') != profile + '/' + origin['session']
            or request.get('to_gw') != origin['gateway']
            or request.get('from') != 'gw:' + owner['gateway']
            or binding['task_record_key'] != '/'.join(owner[k] for k in ('profile', 'board', 'task_id'))):
        raise ValueError('origin_route_mismatch')
    return binding


def receive(request, client, *, profile, publisher_token):
    """Forward the exact immutable envelope; CP authenticates the ORIGIN route.

    Owner publication authority is not origin acceptance authority. The CP must
    check the credential against the addressed origin, not the binding's owner.
    """
    if is_delegated_child_context() or is_delegated_child_process_context():
        raise ValueError('origin_delegated_mutation_forbidden')
    if not publisher_token or not publisher_token.strip():
        raise ValueError('origin_publisher_credential_required')
    binding = _binding(request, profile)
    receipt = client._request('POST', '/v1/origins/accept', body={'request': request},
                              publisher_token=publisher_token)
    if (not isinstance(receipt, dict) or receipt.get('status') != 'accepted'
            or receipt.get('request_id') != request['id']
            or receipt.get('binding_id') != binding['binding_id']
            or receipt.get('owner') != binding['owner'] or receipt.get('origin') != binding['origin']
            or receipt.get('binding_hash') != _digest(binding)
            or type(receipt.get('publication_version')) is not int
            or receipt['publication_version'] < binding['publication_version']
            or not isinstance(receipt.get('resolved_session'), str)
            or not receipt['resolved_session'].strip()):
        raise ValueError('origin_authoritative_receipt_invalid')
    return receipt


def command(args, client, as_json):
    del as_json
    try:
        raw = sys.stdin.read() if args.request_file == '-' else Path(args.request_file).read_text(encoding='utf-8-sig')
        result = receive(json.loads(raw), client, profile=get_active_profile_name(),
                         publisher_token=get_secret_str('HERMES_CP_CARD_PUBLISHER_TOKEN'))
    except ControlPlaneError as exc:
        # Never expose CP details (which may contain credentials, envelope or chat data).
        rejected = exc.status is not None and 400 <= exc.status < 500
        result = {'status': 'rejected' if rejected else 'pending',
                  'code': 'origin_authorization_failed' if exc.status in (401, 403) else 'origin_accept_unavailable',
                  'handoff_complete': False}
    except (ValueError, KeyError, TypeError, OSError):
        result = {'status': 'pending', 'code': 'origin_accept_unverified', 'handoff_complete': False}
    print(json.dumps(result))
    return 0 if result.get('status') == 'accepted' else 1
