"""Authenticated query-ID-only recovery; never applies or retries an input.

CP matches the complete frozen args and canonical route against immutable stored
choice/proof IDs in a read-only transaction. No new proof or effect is minted.
"""
from __future__ import annotations

import re

from agent.secret_scope import get_secret_str
from hermes_cli.aurora_bb_binding.records import Records, name
from hermes_cli.aurora_bb_binding.runtime import checked_binding, configured_source
from hermes_cli.control_plane import ControlPlaneClient
from hermes_cli.profiles import get_active_profile_name
from .apply import checked_receipt
from .verify import canonical, exact, read, request_id, require, route, uuid4


def receipt(query_id):
    """Return only an exact persisted public receipt; absence remains unknown."""
    request_id(query_id)
    source, records, profile = configured_source(), Records(), get_active_profile_name()
    require(name(records.gateway) and name(profile) and profile != 'custom')
    query = read(records, query_id)
    args = exact(query['args'], 'version operation_id response_ref binding_request_id binding choice')
    require(type(args['version']) is int and args['version'] == 1)
    uuid4(args['operation_id'])
    uuid4(args['response_ref'])
    require(query_id == 'bb-owner-receipt-' + args['operation_id'])
    require(request_id(args['binding_request_id']) != query_id)
    binding = args['binding']
    require(type(binding) is dict)
    scope = dict(gateway=records.gateway, profile=profile, board=binding.get('board'))
    require(name(scope['board']))
    task = binding.get('task')
    require(type(task) is str and re.fullmatch(r't_[A-Za-z0-9_-]{1,100}', task) is not None)
    checked_binding(dict(binding=binding), scope, task)
    for pair in binding['choices']:
        require(len(pair['label']) <= 60 and len(pair['value']) <= 120)
    pair = args['choice']
    require(any(canonical(pair) == canonical(item) for item in binding['choices']))
    route(query, source['gateway'], records.gateway, '/'.join((profile, scope['board'], task)),
          'bb-owner-choice-receipt')
    require(query['state'] in ('leased', 'waiting') and query['done_at'] is None)
    token = get_secret_str('HERMES_CP_BB_OWNER_CHOICE_TOKEN')
    require(type(token) is str and bool(token.strip()))
    result = ControlPlaneClient(token=token).request('POST', '/v1/private/bb-owner-choice/receipt',
        body=dict(task=task, args=args))
    return checked_receipt(result, args)
