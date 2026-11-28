"""Adapt the owner-qualified closure to the core presentation stages, without I/O. [daveey]"""
from copy import deepcopy

from hermes_session_state_panel_helpers import key, _aliases, _matches


def _resolution(row, graph_key, episode, resolutions, requests, *, requests_known=True, same_gateway=()):
    matches = [(i, r) for i, r in enumerate(requests)
               if any(_matches(row, a, same_gateway) for a in _aliases(r))]
    request_ids = {r.get('requestId') for _, r in matches}
    known_ids = {r.get('requestId') for r in requests}
    live_ids = {r.get('requestId') for _, r in matches
                if r.get('state') in ('open', 'needs_context') and not r.get('resolution')}
    accepted = [r for r in resolutions if episode is not None
                and r.get('card') == graph_key and r.get('episode') == episode
                and r.get('delivery') == 'committed'
                and (not request_ids or r.get('request_id') in request_ids)
                and (r.get('request_id') not in known_ids or r.get('request_id') in request_ids)]
    answered = {r.get('request_id') for r in accepted}
    consumed = {i for i, r in matches if r.get('requestId') in answered}
    # A sibling remains live; an answer still removes its own request immediately.
    if not accepted or live_ids - answered or not requests_known:
        return None, consumed
    return deepcopy(accepted[-1]), consumed


def panel_bundle(inputs, *, now, resolutions=()):
    """Keep graph identities separately from surface keys; never key hydration by bare card ID."""
    parts = inputs['parts']
    identity = parts['identity']
    graph = inputs['dependency_graph']
    aliases = list(inputs.get('gateway_aliases') or [])
    gateway = identity.get('gateway') or 'local'
    same_gateway = frozenset([gateway, *aliases])
    rows = {}
    requests = inputs.get('requests') or []
    requests_known = not any(name.startswith('requests:') for name in inputs.get('errors') or {})
    consumed = set()
    for graph_key, source in graph['rows'].items():
        row = deepcopy(source)
        row.update(gateway=row.get('gateway') or identity.get('gateway') or 'local',
                   profile=row.get('profile') or identity.get('profile') or 'default',
                   board=row.get('board') or 'default', state_key=graph_key)
        expiry = row.get('source_expires_at')
        if type(expiry) in (int, float) and now >= expiry:
            row['stale'] = True
        episode = graph['episodes'].get(graph_key)
        row['resolution'], own_consumed = _resolution(
            row, graph_key, episode, resolutions, requests,
            requests_known=requests_known, same_gateway=same_gateway)
        consumed.update(own_consumed)
        rows[graph_key] = row
    cards = {}
    for graph_key, row in rows.items():
        parents = [rows[p] for p in graph['parents'].get(graph_key, []) if p in rows]
        cards[key(row)] = {'board': row['board'], 'profile': row['profile'], 'detail': {
            'task': row, 'owner': row['gateway'], 'events': row.get('events') or [],
            'qualified_parents': parents,
            'links': {'parents': [p['id'] for p in parents]}, 'link_tasks': parents}}
    return {**deepcopy(inputs.get('runtime') or {}),
            'gateway': gateway, 'gateway_aliases': aliases, 'profile': identity.get('profile') or 'default',
            'session': inputs['tip'], 'lineage': list(parts.get('ids') or []),
            'computed_at': inputs.get('acquired_at', now), 'qualified_cards': True, 'cards': cards,
            'tasks': [r for r in rows.values() if r.get('linked')],
            'closure': [r for r in rows.values() if not r.get('linked')],
            'done': [r for r in rows.values() if r.get('status') in ('done', 'archived')],
            'requests': [deepcopy(r) for i, r in enumerate(requests) if i not in consumed],
            'input_errors': sorted(set(parts.get('errors') or {}) | set(inputs.get('errors') or {}))}
