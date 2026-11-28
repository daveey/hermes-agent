"""Pure panel classification stages owned by SessionState v2. [daveey]"""
import hashlib
import json
from typing import cast
import hermes_session_state_hierarchy as _hierarchy
import hermes_session_state_actionability as _actionability
from hermes_session_state_panel_rows import classify_row
from hermes_session_state_panel_helpers import (
    SECTIONS,
    TERMINAL,
    _aliases,
    _matches,
    _relative,
    agent_hold,
    agent_hold_text,
    ago,
    ask,
    clean,
    text,
    decision_text,
    done_meta,
    header_label,
    human_owned,
    key,
    number,
    obj,
    observation,
    owned_card,
    pacific,
    published_status,
    recorded,
    relative,
    row_view,
    seconds,
    section_pips,
    spend_escalation_overdue,
    spend_overdue_text,
    triage_label,
    triage_overdue,
    wait_info,
    wait_parents,
)

def reduce_panel(bundle, *, now, requests=None, subagents=None, processes=None, rentals=None, projector=None, wire=False) -> dict:
    """Return JSON-safe PanelModel v1. Inputs are snapshots, and are never mutated."""
    sections = {s: [] for s in SECTIONS}
    rows_by_key = {}
    diagnostic_rows = {}
    dependency_prefixes = {}
    human_dependency_waits = {}
    requests = list(requests if requests is not None else bundle.get('requests') or [])
    used, seen = set(), set()
    # The serving gateway's own names (board name + install owner id). Only these are equated, never a foreign one.
    same_gateway = frozenset(g for g in [bundle.get('gateway'), *(bundle.get('gateway_aliases') or [])] if g) if bundle.get('gateway') else frozenset()
    def live_request(row):
        return any(r.get('state') in ('open', 'needs_context') and not r.get('resolution')
                   and any(_matches(row, a, same_gateway) for a in _aliases(r)) for r in requests)
    read_at = number(bundle.get('computed_at')) or now
    for raw in [*(bundle.get('tasks') or []), *(bundle.get('closure') or [])]:
        classify_row(raw, bundle=bundle, now=now, requests=requests, projector=projector, wire=wire, sections=sections, rows_by_key=rows_by_key, diagnostic_rows=diagnostic_rows, dependency_prefixes=dependency_prefixes, human_dependency_waits=human_dependency_waits, used=used, seen=seen, same_gateway=same_gateway, live_request=live_request, read_at=read_at)
    _unlinked_asks(bundle, requests, used, sections, same_gateway)
    _recorded_decisions(requests, sections, rows_by_key, same_gateway, now, wire)
    _runtime_rows(bundle, subagents, processes, rentals, sections, seen, now, wire, projector)
    _done_rows(bundle, sections, seen, diagnostic_rows, now, wire)
    aged_keys = _triage_attention(sections, rows_by_key, bundle, now, wire)
    classified = {v['key']: {'section': s, **v} for s, views in sections.items() for v in views}
    hidden = {key(row) for row in bundle.get('closure') or []}
    for section, views in sections.items():
        sections[section] = [v for v in views if v['key'] not in hidden]
    groups = _hierarchy.project(sections, rows_by_key, bundle, key=key, row_view=row_view,
                                successors=lambda row: wait_parents(row, bundle),
                                terminal=TERMINAL, prefixes=dependency_prefixes)
    _group_attention(groups, bundle, requests, same_gateway, live_request, now, wire, aged_keys)
    _diagnostics(sections, groups, diagnostic_rows, bundle, now, same_gateway, human_dependency_waits)
    header = _header(bundle, sections, aged_keys)
    result = {'version': 1, 'header': header, 'sections': sections,
              'groups': groups, 'diagnostics': list(bundle.get('input_errors') or [])}
    if bundle.get('qualified_cards'):
        result['classified'] = classified
    if wire:
        result = cast(dict, _relative.encode(result))
    result['revision'] = hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return result


def _unlinked_asks(bundle, requests, used, sections, same_gateway):
    for i, r in enumerate(requests):
        if i not in used and r.get('state') in ('open', 'needs_context') and not r.get('resolution'):
            # A linked card no longer waiting for a person cannot revive an obsolete mirror ask.
            aliases = _aliases(r)
            linked = [t for t in bundle.get('tasks') or [] if any(_matches({**t, 'gateway': t.get('gateway') or (bundle.get('gateway') if not t.get('remote') and t.get('source') != 'replica' else None), 'profile': t.get('profile') or bundle.get('profile'), 'board': t.get('board') or 'default'}, a, same_gateway) for a in aliases)]
            if linked and not any(human_owned(t) for t in linked):
                continue
            sections['needs_you'].append(ask({}, r))
    for view in sections['needs_you']:
        for action in view['actions']:
            if action.get('kind') == 'decide':
                # The adapter supplies install-id aliases from trusted local identity.
                # Never equate a foreign request owner to the serving connection.
                if same_gateway:
                    action['source_owner'] = obj(action.get('owner')).get('gatewayId') in same_gateway
                else:
                    # Unenrolled/older readers have no trusted route identity.
                    # Keep their existing verified owner GET, not an ambient route.
                    action.pop('admission', None)


def _recorded_decisions(requests, sections, rows_by_key, same_gateway, now, wire):
    views = {x['key']: x for s in SECTIONS for x in sections[s]}
    for r in requests:
        if not recorded(r):
            continue
        # One status line next to the card the answer unblocks (or as its own row for a card-less ask), never a
        # second block: it disappears when the request resolves, i.e. once delivery is confirmed.
        info = {'request_id': r.get('requestId'), 'text': decision_text(r, now, wire=wire)}
        owner = next((views[k] for k, row in rows_by_key.items() if k in views and any(_matches(row, a, same_gateway) for a in _aliases(r))), None)
        if owner is not None and 'decision' not in owner:
            owner['decision'] = info
            # Suppress only the redundant answered-ask placeholder. Delivery is a
            # separate line, never a replacement for the owner's execution status.
            if owner['detail'] == 'blocked · answered':
                owner['detail'] = ''
        elif owner is None:
            own = obj(r.get('owner'))
            v = row_view({'id': r.get('requestId'), 'title': r.get('title'), 'gateway': own.get('gatewayId'), 'profile': own.get('profile')}, 'decision')
            v['key'] = 'decision:' + str(r.get('requestId'))
            v['decision'] = info
            sections['waiting'].append(v)


def _runtime_rows(bundle, subagents, processes, rentals, sections, seen, now, wire, projector):
    for kind, rows in (('subagent', subagents if subagents is not None else bundle.get('subagents') or []),
                       ('process', processes if processes is not None else bundle.get('processes') or []),
                       ('machine', rentals if rentals is not None else bundle.get('rentals') or [])):
        for raw in rows:
            row = dict(raw)
            row['id'] = row.get('id') or row.get('subagent_id') or row.get('session_id')
            row['title'] = row.get('title') or row.get('goal') or row.get('command') or row.get('name') or row['id']
            v = row_view(row, kind)
            v['key'] = kind + ':' + v['key']
            if v['key'] in seen:
                continue
            seen.add(v['key'])
            ev = observation(row, now, kind, projector) if kind != 'machine' else {'state': 'running'}
            terminal = {'canceled': 'cancelled'}.get(text(row.get('runtime_state')), row.get('runtime_state'))
            if terminal in ('failed', 'lost', 'succeeded', 'cancelled'):
                ev = {'state': terminal}
            if kind == 'process' and row.get('work_id') and bundle.get('session') and row.get('gateway') and row.get('profile'):
                v['actions'].append({'kind': 'open_process', 'label': 'Open process',
                    'target': {'id': row['work_id'], 'session': bundle['session'],
                               'gateway': row['gateway'], 'profile': row['profile']}})
            v.update(evidence_state=ev.get('state'), detail='rented machine' if kind == 'machine' else ev.get('state', 'unknown').replace('_', ' ') + (f' ({ev["unknown_reason"].replace("_", " ")})' if ev.get('unknown_reason') else ''))
            state = ev.get('state') or 'unknown'
            section = {'running': 'running', 'failed': 'stuck', 'lost': 'stuck', 'cancelled': 'stuck', 'succeeded': 'done'}.get(state, 'waiting')
            if state == 'unknown' and ev.get('last_known_state') == 'running':
                v['last_wait_kind'] = 'agent'
            sections[section].append(v)


def _done_rows(bundle, sections, seen, diagnostic_rows, now, wire):
    done_seen = set()
    for row in sorted(bundle.get('done') or [], key=lambda r: number(r.get('completed_at')), reverse=True):
        if row.get('status') not in ('done', 'archived') or row.get('unfinished') or row.get('stale') or row.get('partial_source_unknown'):
            continue
        k = key(row)
        if k in done_seen or k in seen:
            continue
        done_seen.add(k)
        v = row_view(row)
        result = clean(row.get('result'))
        meta = done_meta(row)
        finished = seconds(row.get('completed_at'))
        done_age = (relative(finished, 'ago') if wire else ago(finished, now)) if finished > 0 else ''
        if meta:
            v['detail'] = ' · '.join(p for p in [done_age, meta['detail']] if p)
            v['details'] = [*meta['details'], *([result] if result else [])]
        else:
            clipped = result if len(result) <= 80 else result[:79].rstrip() + '…'
            v['detail'] = ' · '.join(p for p in [done_age, clipped] if p)
        if done_age:
            v['details'].insert(0, f'completed {pacific(finished)}')
        sections['done'].append(v)
        diagnostic_rows[k] = row


def _triage_attention(sections, rows_by_key, bundle, now, wire):
    aged_keys = set()
    for section, views in sections.items():
        if section != 'needs_you':
            for view in views[:]:
                source_row = rows_by_key.get(view['key'], {})
                if not source_row.get('resolution') and triage_overdue(source_row, bundle, now):
                    view['attention'] = 'triage_overdue'
                    view['detail'] = 'overdue triage · ' + view.get('detail', '')
                    aged_keys.add(view['key'])
                    if section != 'stuck':
                        views.remove(view)
                        sections['stuck'].append(view)
    for views in sections.values():
        for view in views:
            source_row = rows_by_key.get(view['key'], {})
            if source_row.get('status') == 'triage':
                age = triage_label(source_row, bundle, now, wire=wire)
                view['detail'] = (view.get('detail', '') + ' · ' + age).strip(' ·')
                view['details'].append(age)
    return aged_keys


def _group_attention(groups, bundle, requests, same_gateway, live_request, now, wire, aged_keys):
    for group in groups:
        detail = obj(owned_card(group, bundle).get('detail'))
        card = {**obj(detail.get('task')), **({'events': detail['events']} if 'events' in detail else {}), **group}
        if card.get('resolution'):
            resolution = card['resolution']
            label = resolution.get('label') or resolution.get('action') or 'resolved'
            at = number(resolution.get('at'))
            when = relative(at, 'ago') if wire else ago(at, now)
            group.update(section='waiting', wait_kind='agent',
                         detail=f'unblocked by you · {label} · {when}')
            continue
        matches = [r for r in requests if any(_matches(card, a, same_gateway) for a in _aliases(r))]
        # Canonical retirement outranks a preserved board human_request, just as
        # for ordinary rows. Groups must never revive dismissed attention.
        if live_request(card) or (human_owned(card) and not matches):
            group.update(section='needs_you', detail='waiting on you to answer the current request')
        elif human_owned(card) and matches:
            state = matches[0].get('state') or 'dismissed'
            group.update(section='waiting', wait_kind='agent',
                         detail=f"request {state} · waiting on this chat's agent to continue")
        elif not card.get('stale') and wait_info(card, now, wire=wire).get('kind'):
            group.update(section='waiting', wait_kind=wait_info(card, now, wire=wire)['kind'],
                         detail=wait_info(card, now, wire=wire)['text'])
        elif agent_hold(card, bundle) and spend_escalation_overdue(card, bundle, now):
            group.update(section='stuck', reason='stalled',
                         detail='stalled: ' + spend_overdue_text(card, bundle, now, wire=wire))
        elif agent_hold(card, bundle):
            group.update(section='waiting', wait_kind='agent',
                         detail=agent_hold_text(card, bundle))
        if group.get('status') == 'triage':
            if group.get('section') != 'needs_you' and triage_overdue(card, bundle, now):
                group.update(section='stuck', attention='triage_overdue',
                             detail='overdue triage · ' + group.get('detail', ''))
                aged_keys.add(group['key'])
            age = triage_label(card, bundle, now, wire=wire)
            group['detail'] += ' · ' + age
            group['details'].append(age)


def _diagnostics(sections, groups, diagnostic_rows, bundle, now, same_gateway, human_dependency_waits):
    # After all row/ask/group construction: no diagnostic can influence any
    # classifier, decision binding, action, wait palette or hierarchy.
    for view in [v for values in sections.values() for v in values] + groups:
        if view.get('kind') == 'card':
            source_row = diagnostic_rows.get(view['key'], view)
            _actionability.present(view, source_row, owned_card(source_row, bundle),
                                   now=now, terminal=TERMINAL, serving=same_gateway,
                                   human_dependency=human_dependency_waits.get(view['key']))
    # Open session names the card's own chat; the chat this panel already shows (any compression ancestor) is not one.
    here = {str(s) for s in [bundle.get('session'), *(bundle.get('lineage') or [])] if s}
    for view in [v for values in sections.values() for v in values] + groups:
        view['actions'] = [a for a in view.get('actions') or [] if not (a.get('kind') == 'open_session' and str(obj(a.get('target')).get('session')) in here)]


def _header(bundle, sections, aged_keys):
    outcome = obj(bundle.get('outcome_json') or bundle.get('outcome'))
    counts = {s: len(sections[s]) for s in SECTIONS}
    pips = [pip for s in SECTIONS for pip in section_pips(s, sections[s])]
    # Every waiting row waits on CI or a deploy: the header dot paints light blue (live authority only).
    delivery = counts['waiting'] > 0 and all(v.get('wait_kind') for v in sections['waiting'])
    wait_kind = 'agent' if any(v.get('wait_kind') == 'agent' for v in sections['waiting']) else next((v.get('wait_kind') for v in sections['waiting']), None)
    status = published_status(outcome)
    # Presentation fallback only: legacy outcome.kind is never a status envelope.
    # An unavailable outcome does not make otherwise readable panel rows unknown.
    row_errors = [e for e in bundle.get('input_errors') or [] if e != 'session outcome unavailable']
    derived = ('unknown' if row_errors else
               'needs-you' if counts['needs_you'] else
               'stuck' if counts['stuck'] else
               'running' if counts['running'] else
               'waiting' if counts['waiting'] or counts['ready'] else 'idle')
    state = status['kind'] if status else derived
    label = header_label(state, status)
    source = 'canonical' if status else 'derived'
    header = {'state': state, 'status': status, 'source': source, 'label': label, 'counts': counts, 'pips': pips}
    if aged_keys:
        header['attention'] = 'triage_overdue'
        header['label'] = 'overdue triage · ' + label
    if delivery and state == 'waiting' and not (counts['needs_you'] or counts['stuck'] or counts['running']):
        header['wait_kind'] = wait_kind
    return header
