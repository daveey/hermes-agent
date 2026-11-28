"""Current lifecycle episode and overdue attention; never an ask or permission.

Detached timestamps can travel through replicas and annotation snapshots. Only
source acquisition reads events; clock transitions reuse that captured evidence.
"""
import json
import math
import sqlite3

TRIAGE_AFTER_S = 600
_FIXED = {
    'spend_budget_triaged': 'triage', 'spend_budget_held': 'triage', 'decision_retained': 'triage',
    'contained': 'triage', 'gave_up': 'triage', 'supervisor_escalated': 'triage',
    'decision_protected_stopped': 'triage', 'block_loop_detected': 'triage', 'agent_block_escalated': 'triage',
    # kanban_block_policy recheck sweep (blocked -> triage) and kanban_refusal_fallback/kanban_retain's
    # pending-spend-decision safety stop (ready -> triage).
    'ask_rechecked': 'triage', 'decision_hold_restricted': 'triage',
    # kanban_stop_ended's local-shadow administrative stop (ended run -> triage).
    'administrative_stop_restricted': 'triage',
    'claimed': 'running', 'spawned': 'running', 'unblocked': 'ready', 'triage_swept': 'ready',
    'scheduled': 'scheduled', 'continued': 'scheduled', 'blocked': 'blocked',
    'completed': 'done', 'archived': 'archived', 'review_requested': 'review',
    'specified': 'todo', 'decomposed': 'todo', 'dependency_wait': 'todo',
}
_PAYLOAD = {'created', 'status', 'reopened', 'no_progress_escalated',
            # Wakes and reopens record their own landing only in the payload.
            'condition_met', 'continuation_woken', 'review_reopened', 'changes_requested'}
_PROMOTED = {'promoted', 'promoted_manual', 'unblocked'}
# Writers that record their landing in ``payload.status`` (as kanban_sync_divergence._landing reads it): the
# recorded status wins over the kind's default. ``block_task``/``route_block`` land an exhausted budget or a
# workspace-source refusal loop in ``triage`` under a ``blocked`` event; ``continue_task`` records its landing.
_RECORDED = {'blocked', 'continued', 'scheduled', 'block_loop_detected', 'dependency_wait'}
# ``blocked`` events written before block_task recorded a landing: these re-kinds landed ``triage``.
_TRIAGE_REKINDS = frozenset({'continuation_exhausted', 'goal_unachievable'})
_STATUSES = frozenset({'triage', 'todo', 'ready', 'running', 'blocked', 'scheduled', 'review', 'done', 'archived'})
# kanban_transfer.import_board parks dir/worktree cards in triage and records it only as ``parked``.
_IMPORTED = 'imported'
LIFECYCLE_KINDS = tuple(sorted(set(_FIXED) | _PAYLOAD | _PROMOTED | {_IMPORTED}))
# [daveey] A person's "Keep parked" on an overdue triage card (user-steps writes it from the Desktop decision
# operation). Not a lifecycle move: the card stays in triage. It quiets overdue attention for PARK_QUIET_S, or until
# the next lifecycle event (a repeated hold included), whichever comes first. Never an ask, release or permission.
PARK_ACK = 'triage_park_acknowledged'
PARK_QUIET_S = 86400
ATTENTION_KINDS = tuple(sorted(set(LIFECYCLE_KINDS) | {PARK_ACK}))


def landing(kind, payload):
    """Status one lifecycle event left the card in, else None (not a lifecycle move)."""
    if kind == _IMPORTED:
        return 'triage' if payload.get('parked') is True else None
    recorded = payload.get('status')
    recorded = recorded if recorded in _STATUSES else None
    if kind in _PROMOTED:
        return recorded or 'ready'
    if kind in _PAYLOAD:
        return recorded
    if kind in _RECORDED and recorded:
        return recorded
    if kind == 'blocked' and payload.get('rekind_reason') in _TRIAGE_REKINDS \
            and not payload.get('shared_blocker_probe'):
        return 'triage'
    return _FIXED.get(kind or '')


def _epoch(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else None


def _obj(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _event_order(event):
    """Display chronology: timestamp, consistent UUIDv7 precision, then stable ID.

    Same-second UUID order follows kanban_sync_divergence; backfilled UUIDs do
    not represent origin time. This does not grant lifecycle authority.
    """
    from hermes_cli.kanban_shared_blocker_fence import consistent_uid_milliseconds

    at = event['created_at']
    ms = consistent_uid_milliseconds(event.get('uid'), int(at))
    identity = event.get('id')
    return at, at * 1000 if ms is None else ms, identity if type(identity) is int else 0


def current_entry(row):
    """First event in the current consecutive triage episode, else unknown.

    No creation/update/heartbeat fallback. Repeated holds retain even an unknown
    first timestamp; a later valid hold cannot fabricate the missing entry.
    """
    if row.get('status') != 'triage' or row.get('stale') or row.get('partial_source_unknown'):
        return None
    if 'triage_entered_at' in row:
        return _epoch(row['triage_entered_at'])
    # Keep each already-derived landing with its event: payloads can contain large
    # checkpoint prose, and deriving it again after sorting reparses that prose.
    events = [(event, landing(event.get('kind'), _obj(event.get('payload'))))
              for event in row.get('events') or () if isinstance(event, dict)]
    events = [(event, landed) for event, landed in events if landed is not None]
    # Imported histories have arrival IDs, not lifecycle order. An invalid lifecycle
    # clock cannot be positioned safely; do not sort it before an exit and invent age.
    if any(_epoch(event.get('created_at')) is None for event, _landed in events):
        return None
    phase, entered, episode = None, None, []
    # ``arrived`` is the caller's order (annotate reads ORDER BY id).
    for arrived, (event, landed) in sorted(enumerate(events), key=lambda item: _event_order(item[1][0])):
        if landed == 'triage' and phase != 'triage':
            entered, episode = event['created_at'], []
        elif landed != 'triage':
            entered = None
        episode.append(arrived)
        phase = landed
    if phase != 'triage':
        return None
    # An episode event that arrived before the chosen entry but carries a strictly later clock (a future-dated
    # entry followed by a sane repeated hold) leaves the real entry unknowable: never let the repeat stand in.
    first = episode[0]
    if any(arrived < first and events[arrived][0]['created_at'] > entered for arrived in episode):
        return None
    return entered


def quiet_until(row):
    """End of a person's Keep-parked acknowledgement of the current triage episode, else None.

    Only an acknowledgement that is the newest lifecycle-or-ack event of the current episode counts: any later
    lifecycle event (a repeated hold, a landing elsewhere) ends it. Detached rows carry ``triage_quiet_until``.
    """
    if 'triage_quiet_until' in row:
        return _epoch(row['triage_quiet_until'])
    entered = current_entry(row)
    if entered is None:
        return None
    events = [event for event in row.get('events') or () if isinstance(event, dict)
              and (event.get('kind') == PARK_ACK
                   or landing(event.get('kind'), _obj(event.get('payload'))) is not None)]
    if not events or any(_epoch(event.get('created_at')) is None for event in events):
        return None
    last = max(events, key=_event_order)
    if last.get('kind') != PARK_ACK or last['created_at'] < entered:
        return None
    return last['created_at'] + PARK_QUIET_S


def quiet(row, *, now):
    # A future-dated acknowledgement cannot stretch the window beyond a day from now.
    until = quiet_until(row)
    return until is not None and until - PARK_QUIET_S <= now < until


def overdue(row, *, now):
    # Every triage cause ages, an explicitly stopped retained scope included: red is overdue attention only,
    # never an ask, a release or a claim that execution is pending. A current Keep-parked acknowledgement quiets it.
    entered = current_entry(row)
    return (entered is not None and entered <= now and now - entered > TRIAGE_AFTER_S
            and not quiet(row, now=now))


def next_transition(row, *, now):
    entered = current_entry(row)
    if entered is None or entered > now or overdue(row, now=now):
        return None
    crossing = entered + TRIAGE_AFTER_S
    until = quiet_until(row)
    if until is not None and quiet(row, now=now):
        crossing = max(crossing, until)
    return math.nextafter(crossing, math.inf)


def annotate(conn, rows):
    """Batch capture lifecycle evidence inside the caller's source transaction.

    Only triage cards need histories. Callers retain this detached result under
    their existing source revision memo; elapsed clock passes never call here.
    """
    rows = list(rows)
    from hermes_cli import kanban_retained_status as retained
    targets = {str(row['id']) for row in rows if row.get('status') == 'triage'}
    events = {tid: [] for tid in targets}
    # One statement per call and none without a triage card: hot membership passes call this per status set,
    # so no schema probe. A board without the event columns reads as unknown entry, never a fabricated age.
    found = None
    if targets:
        try:
            cursor = conn.execute(
                'SELECT * FROM task_events '
                'WHERE task_id IN (SELECT value FROM json_each(?)) '
                'AND kind IN (SELECT value FROM json_each(?)) ORDER BY id',
                (json.dumps(sorted(targets)), json.dumps(sorted(set(ATTENTION_KINDS) | retained._RELEVANT))))
            # Legacy unsynced schemas lack uid. Capture optional portable identity
            # without another schema query or turning those working boards unknown.
            columns = [column[0] for column in cursor.description]
            found = [dict(zip(columns, values)) for values in cursor.fetchall()]
        except sqlite3.OperationalError as exc:
            if 'no such' not in str(exc):
                raise
        for event in found or ():
            if event['kind'] in ATTENTION_KINDS:
                events[str(event['task_id'])].append(event)
    # Both reducers see the caller's same source snapshot; shared rows are hydrated once.
    retained.annotate(conn, rows, events=found)
    for row in rows:
        history = {'status': row.get('status'), 'events': events.get(str(row['id']), ())}
        row['triage_entered_at'] = current_entry(history)
        # This exact captured history already established its episode (including
        # an unknown one); acknowledgement derivation need not walk it again.
        history['triage_entered_at'] = row['triage_entered_at']
        # Present only while acknowledged, so unacknowledged cards keep their exact detached shape.
        until = quiet_until(history)
        if until is None:
            row.pop('triage_quiet_until', None)
        else:
            row['triage_quiet_until'] = until
    return rows


def marker(card):
    entered = current_entry(card)
    if entered is None:
        return set()
    key = str(card.get('key') or card['id'])
    clock = {'entered_at': entered}
    until = quiet_until(card)
    if until is not None:
        clock['quiet_until'] = until
    return {(key, 'triage:' + json.dumps(clock, sort_keys=True), False)}


def entries(markers):
    """Owner-qualified, lineage-deduplicated detached clocks."""
    return {key: json.loads(bucket[len('triage:'):]) for key, bucket, _ in markers if bucket.startswith('triage:')}


def _detached(value):
    return {'status': 'triage', 'triage_entered_at': value['entered_at'],
            **({'triage_quiet_until': value['quiet_until']} if 'quiet_until' in value else {})}


def project(row, markers, *, now):
    """Operational red counts, kept separate from human-only needs_you."""
    clocks = entries(markers)
    aged = {key for key, value in clocks.items() if overdue(_detached(value), now=now)}
    # Human asks are already red. Count each card exactly once, including lineage aliases.
    aged -= {key for key, bucket, _ in markers if bucket == 'blocked'}
    if aged:
        row['kanban_triage_attention'] = {
            'count': len(aged), 'refs': sorted(aged),
            'parked': len(aged & {key for key, _, parked in markers if parked}),
            'held': len(aged & {key for key, bucket, _ in markers if bucket == 'held'}),
            'stalled': len(aged & {key for key, bucket, _ in markers if bucket == 'stalled'}),
        }
    else:
        row.pop('kanban_triage_attention', None)


def deadlines(markers, *, now):
    return [at for value in entries(markers).values()
            if (at := next_transition(_detached(value), now=now)) is not None]
