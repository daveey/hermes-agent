"""Single-classifier SessionState reduction and surface projections. [daveey]"""
from copy import deepcopy

from hermes_session_state_panel import reduce_panel
from hermes_session_state_panel_helpers import key
from hermes_session_state_panel_inputs import panel_bundle
from hermes_session_state_schema import Ask, Card, Header, Identity, SessionState
from hermes_session_state_settlement import evidence, receipt, settle

COLOURS = {'needs_you': 'red', 'stuck': 'red', 'attention': 'amber', 'running': 'blue',
           'waiting': 'blue', 'done': 'green', 'unknown': 'grey', 'muted': 'grey', 'idle': 'grey'}


def _blocked(view):
    section = view.get('section')
    if section in ('running', 'done'):
        return None
    if section == 'needs_you':
        return 'human'
    if view.get('evidence_state') == 'unknown' and (not view.get('parked') or
            (view.get('last_wait_kind') and not view.get('wait_kind'))):
        return 'unknown'
    if view.get('wait_kind'):
        return view['wait_kind']
    if any(a.get('role') == 'dependency' for a in view.get('actions') or []):
        return 'card'
    return 'capacity' if section == 'ready' else 'agent'


def _cards(bundle, panel, graph):
    out = {}
    for row in [*bundle['tasks'], *bundle['closure']]:
        state_key = row['state_key']
        view = panel['classified'].get(key(row), {})
        section = view.get('section', 'waiting')
        stale = bool(row.get('stale') or row.get('partial_source_unknown'))
        out[state_key] = Card(
            key=state_key, id=row['id'], board=row['board'], gateway=row['gateway'], title=row.get('title') or row['id'],
            lifecycle=row.get('status') or 'unknown', blocked_on='unknown' if stale else _blocked(view),
            detail=view.get('detail') or view.get('situation') or '',
            parents=list(graph['parents'].get(state_key, [])), linked=bool(row.get('linked')),
            via=row.get('via'), run={'id': row['current_run_id']} if row.get('current_run_id') else None,
            source={'freshness': 'unknown' if stale else 'live', 'synced_at': row.get('synced_at')},
            block_episode=graph['episodes'].get(state_key), resolution=row.get('resolution'),
            red=not stale and not row.get('resolution') and (section == 'needs_you' or
                view.get('attention') == 'triage_overdue'), section=section,
            wait_kind=view.get('wait_kind'), last_wait_kind=view.get('last_wait_kind'),
            eta=view.get('wait_eta') if type(view.get('wait_eta')) in (int, float) else None, view=view)
    return out


def _asks(panel, cards):
    owners = {c.view.get('key'): c.key for c in cards.values()}
    return [Ask(id=str(v.get('request_id') or v['key']), question=v.get('situation') or v['title'],
                card=owners.get(v['key']), choices=deepcopy(v.get('options') or []))
            for v in panel['sections']['needs_you']]


def unified(inputs, *, now, resolutions):
    from hermes_session_state_reducer import _next_change, _session

    parts = dict(inputs['parts'])
    # Canonical views supersede only the same request, including a just-resolved
    # one; unrelated legacy questions remain visible.
    request_refs = [{'request_id': r['requestId'], **r['owner']} for r in inputs.get('requests', [])]
    parts['control_asks'] = [a for a in parts.get('control_asks', [])
                             if a.get('request_ref') not in request_refs]
    prior = (inputs.get('previous_state') or {}).get('settlement') or {}
    if prior.get('identity') == parts['identity']:
        parts['prior'] = prior
    bundle = panel_bundle(inputs, now=now, resolutions=resolutions)
    panel = reduce_panel(bundle, now=now, wire=True)
    from hermes_session_state_runtime import settle_runtime, settle_process_history

    parts = settle_runtime(parts, panel)
    cards = _cards(bundle, panel, inputs['dependency_graph'])
    asks = _asks(panel, cards)
    snapshot, coverage, revisions, failures = evidence(
        parts, cards, asks, now=now, errors=inputs.get('errors', {}))
    asks.extend(Ask(id=a['id'], question=a.get('question') or '', choices=deepcopy(a.get('choices') or []))
                for a in parts.get('control_asks') or [])
    for control in parts.get('control_asks') or []:
        panel['sections']['needs_you'].append({'kind': 'control', 'id': control['id'],
            'key': 'control:' + control['id'], 'title': control.get('question') or 'Needs your response',
            'detail': '', 'details': [], 'actions': []})
    settle_process_history(parts, panel, failures)
    panel['header']['counts'] = {section: len(rows) for section, rows in panel['sections'].items()}
    from hermes_session_state_panel_helpers import section_pips

    panel['header']['pips'] = [p for s, rows in panel['sections'].items() for p in section_pips(s, rows)]
    status, stripe, reason = settle(parts, panel, snapshot, coverage, failures)
    colours = {r.get('wait_kind') for r in panel['sections']['waiting']}
    colour = COLOURS[status]
    if status == 'waiting' and len(colours) == 1:
        colour = {'ci': 'light_blue', 'clock': 'light_blue', 'deploy': 'purple'}.get(next(iter(colours)), colour)
    header = Header(status=status, colour=colour, stripe=stripe, reason_codes=[reason],
                    counts=panel['header']['counts'],
                    pips=[{k: v for k, v in pip.items() if k != 'label'} for pip in panel['header']['pips']])
    sources = {name: {'coverage': s['coverage'], 'reason': s.get('reason')}
               for name, s in snapshot['sources'].items()}
    for name, error in inputs.get('errors', {}).items():
        sources[name] = {'coverage': 'unknown', 'reason': error}
    ident = parts['identity']
    kind = {'needs_you': 'decision', 'stuck': 'unresolved', 'attention': 'unresolved',
            'unknown': 'unresolved', 'idle': 'unresolved'}.get(status, status)
    from hermes_session_state_deadlines import panel_deadlines

    deadlines = panel_deadlines(bundle, panel, now)
    expiry = _next_change(cards, [*inputs['dependency_graph']['rows'].values(),
                                  *bundle.get('processes', []), *bundle.get('subagents', [])], now)
    if expiry is not None:
        deadlines.append(expiry)
    return SessionState(
        identity=Identity(gateway=ident['gateway'], profile=ident['profile'],
                          lineage=inputs['lineage'], tip=inputs['tip']),
        session=_session({'reason': reason}, parts), header=header, cards=cards, asks=asks,
        resolutions=deepcopy(resolutions[-50:]), sources=sources,
        next_change_at=min(deadlines, default=None),
        legacy={'kind': kind, 'reason': reason, 'stripe': stripe},
        sections=panel['sections'], groups=panel['groups'],
        settlement=receipt(parts, coverage, revisions, failures))
