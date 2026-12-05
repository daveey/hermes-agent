"""Request-ID-only binding CLI over the canonical CP read transaction."""
from __future__ import annotations

import json
import re
import sys

from agent.secret_scope import get_secret_str
from hermes_cli.aurora_kanban import AuroraKanbanClient
from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.config_effective import load_user_config_effective
from hermes_cli.control_plane import ControlPlaneError
from hermes_cli.profiles import get_active_profile_name
from .records import BindingRefused, Records, name


def configured_source():
    try:
        section = load_user_config_effective(fail_closed=True).get('bb_owner_response')
    except ConfigBackendUnavailable:
        raise OSError('bb_binding_source_unavailable') from None
    source = section.get('source') if isinstance(section, dict) else None
    if not isinstance(source, dict) or set(source) != {'gateway', 'profile'} or not all(name(v) for v in source.values()):
        raise OSError('bb_binding_source_unavailable')
    return source


def scope_for(record, request_id, source, gateway, profile):
    route = record.get('key', '').split('/') if isinstance(record.get('key'), str) else []
    if (record.get('id') != request_id or record.get('from') != 'gw:' + source['gateway']
            or 'base_version' not in record or record['base_version'] is not None
            or record.get('to_gw') != gateway or record.get('coll') != 'tasks'
            or record.get('action') != 'bb-owner-binding' or record.get('args') != {}
            or len(route) != 3 or profile == 'custom' or route[0] != profile
            or not all(name(v) for v in route[:2])
            or not re.fullmatch(r't_[A-Za-z0-9_-]{1,100}', route[2])):
        raise BindingRefused('bb_binding_request_invalid')
    return dict(gateway=gateway, profile=profile, board=route[1]), route[2]


def checked_binding(result, scope, task):
    value = result.get('binding') if isinstance(result, dict) else None
    expected = dict(version=1, owner_gateway=scope['gateway'], owner_profile=scope['profile'],
                    board=scope['board'], task=task, tenant='babybear')
    if (not isinstance(value, dict) or set(value) != set(expected) | {'generation', 'choices'}
            or type(value.get('version')) is not int or any(value.get(k) != v for k, v in expected.items())
            or not isinstance(value.get('generation'), str) or not re.fullmatch(r'[0-9a-f]{64}', value['generation'])
            or not isinstance(value.get('choices'), list) or not 2 <= len(value['choices']) <= 6
            or any(not isinstance(c, dict) or set(c) != {'label', 'value'}
                   or not isinstance(c['label'], str) or not 0 < len(c['label'].strip()) <= 60
                   or not isinstance(c['value'], str) or not 0 < len(c['value'].strip()) <= 120 for c in value['choices'])
            or len({c['value'].strip() for c in value['choices']}) != len(value['choices'])):
        raise OSError('bb_binding_canonical_response_invalid')
    return value


def produce(request_id):
    source, records, profile = configured_source(), Records(), get_active_profile_name()
    scope, task = scope_for(records.read(request_id), request_id, source, records.gateway, profile)
    token = get_secret_str('HERMES_CP_CARD_PUBLISHER_TOKEN')
    if not token:
        raise OSError('bb_binding_owner_credential_unavailable')
    result = AuroraKanbanClient()._request('POST', '/v1/cards/' + task + '/bb-owner-binding',
                                         body=scope, publisher_token=token)
    return checked_binding(result, scope, task)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print(json.dumps({'ok': False, 'error': 'usage'}))
        return 64
    try:
        out, code = {'ok': True, 'result': produce(argv[0])}, 0
    except BindingRefused as exc:
        out, code = {'ok': False, 'refused': str(exc)}, 2
    except ControlPlaneError as exc:
        detail = exc.detail.get('detail') if isinstance(exc.detail, dict) else None
        refusal = detail.get('code') if isinstance(detail, dict) else None
        if exc.status == 409 and isinstance(refusal, str) and re.fullmatch(r'bb_binding_[a-z_]+', refusal):
            out, code = {'ok': False, 'refused': refusal}, 2
        else:
            out, code = {'ok': False, 'retryable': True, 'error': 'unavailable'}, 3
    except OSError:
        out, code = {'ok': False, 'retryable': True, 'error': 'unavailable'}, 3
    except Exception as exc:  # health: allow BLE001 -- private CLI must never disclose credential or envelope errors
        out, code = {'ok': False, 'error': 'internal_error', 'type': type(exc).__name__}, 1
    print(json.dumps(out, sort_keys=True, ensure_ascii=False))
    return code
