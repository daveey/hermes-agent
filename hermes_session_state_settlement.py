"""Turn/coverage settlement over the single panel classification. [daveey]

This stage does not inspect card lifecycle or human-request prose. Its only card
input is the already classified presentation, shared with every surface.
"""
from copy import deepcopy

from hermes_state_session_status import _coverage, _failures, _SUCCESS, _TURN_REASONS
from hermes_state_session_status_snapshot import assemble


def evidence(parts, cards, asks, *, now, errors):
    """Reuse source fencing/failure seeding, never the v1 card classifier."""
    adapted = dict(parts)
    adapted.pop('card_rows', None)
    waits = []
    for card in cards.values():
        if not card.linked or card.section == 'done':
            continue
        state = 'source_unknown' if card.blocked_on == 'unknown' else (
            'running' if card.section == 'running' else 'waiting')
        waits.append({'id': card.key, 'state': state})
    adapted['card_items'] = ([{'id': a.id, 'question': a.question} for a in asks], waits)
    snapshot, base = assemble(adapted, now=now)
    # Closure reads are required coverage, even when a failed read supplied no
    # row. Otherwise an empty presentation can certify a completed turn green.
    snapshot['required_sources'] = sorted(errors)
    for name, reason in errors.items():
        snapshot['sources'][name] = {'identity': parts['identity'], 'generation': parts['generation'],
                                     'coverage': 'unknown', 'reason': reason,
                                     'revision': reason, 'current_revision': reason}
    coverage, revisions = _coverage(snapshot, parts['identity'], parts['generation'])
    failures = _failures(snapshot, base, parts['generation'], coverage)
    return snapshot, coverage, revisions, failures


def settle(parts, panel, snapshot, coverage, failures):
    """Choose one session verdict from classified rows and qualified runtime evidence."""
    sections = panel['sections']
    counts = {s: len(rows) for s, rows in sections.items()}
    turn = parts['turn']
    own = turn.get('generation') == parts['generation']
    groups = panel['groups']
    if parts['muted']:
        return 'muted', 'blocked', 'muted'
    if counts['needs_you'] or snapshot['asks'] or any(g.get('section') == 'needs_you' for g in groups):
        return 'needs_you', 'stuck', 'human_ask'
    if counts['stuck'] or any(g.get('section') == 'stuck' for g in groups):
        return 'stuck', 'stuck', 'linked_work_stuck'
    if own and turn.get('state') == 'running':
        return 'running', 'waiting', 'own_turn_active'
    if counts['running']:
        return 'running', 'waiting', 'linked_work_running'
    if any(f['id'].startswith('subagent:') for f in failures):
        return 'attention', 'attention', 'linked_work_unsuccessful'
    if counts['waiting'] or counts['ready']:
        rows = sections['waiting'] + sections['ready']
        if any(r.get('evidence_state') == 'unknown' and not r.get('parked') for r in rows):
            return 'waiting', 'none', 'linked_status_unknown'
        external = any(r.get('wait_kind') in ('clock', 'ci', 'deploy', 'card') for r in rows)
        return 'waiting', 'external' if external else 'waiting', 'linked_work_open'
    return _terminal(parts, snapshot, coverage, failures, own)


def _terminal(parts, snapshot, coverage, failures, own):
    work = [w for w in snapshot['work'] if not (
        w.get('passive') is True and w.get('state') in ('watching', 'scheduled'))]
    if any(w.get('state') in ('running', 'waiting', 'pending', 'queued', 'scheduled') for w in work):
        return 'waiting', 'waiting', 'linked_work_open'
    if coverage['state'] != 'complete':
        return 'unknown', 'none', 'source_unknown'
    if failures or any(w.get('state') not in _SUCCESS for w in work):
        linked = any(f['id'] != 'own_turn' for f in failures) or any(w.get('state') not in _SUCCESS for w in work)
        return 'attention', 'attention', 'linked_work_unsuccessful' if linked else 'turn_failed'
    turn = parts['turn']
    if not parts['started'] and turn.get('state') == 'never_started':
        return 'idle', 'none', 'empty'
    if not own:
        return 'attention', 'attention', 'turn_generation_mismatch'
    if turn.get('state') not in _SUCCESS:
        reason = 'turn_failed' if turn.get('state') == 'failed' else (
            turn['reason'] if turn.get('reason') in _TURN_REASONS else 'interrupted')
        return 'attention', 'attention', reason
    return 'done', 'done', 'work_settled'


def receipt(parts, coverage, revisions, failures):
    """Persist failure custody independently of the retiring v1 outcome writer."""
    return {'status_version': 1, 'identity': deepcopy(parts['identity']),
            'generation': parts['generation'], 'coverage': coverage,
            'source_revisions': revisions, 'failures': failures,
            'turn_evidence': deepcopy(parts.get('evidence') or {})}
