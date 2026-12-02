"""Owner-only local-board capture; pure rendering shares the legacy serializer.

Capture is deliberately not a request adapter. The caller owns a short-lived
read transaction and its authorized profile context. Diagnostics may consult
external config/replicas; those are bounded-refresh evidence, not an atomic
cross-database snapshot. No shadow merging or catalog discovery is claimed here.
"""
from collections.abc import Mapping
import time

from hermes_cli import kanban_db
from hermes_cli.kanban_open_asks import board_needs_you
from plugins.kanban.dashboard import board_read


def capture(conn, *, tenant=None, include_archived=False, workflow_template_id=None,
            current_step_key=None, done_limit=80):
    """Capture actual canonical related rows, then discard all retained memo objects.

    Call on the auxiliary capture worker, never on the shared feed. Failure
    propagates for source health; it is not an authoritative empty board.
    """
    return capture_incremental(conn, None, None, tenant=tenant, include_archived=include_archived,
                               workflow_template_id=workflow_template_id, current_step_key=current_step_key,
                               done_limit=done_limit)[0]


def capture_incremental(conn, prev, changed, *, tenant=None, include_archived=False, workflow_template_id=None,
                        current_step_key=None, done_limit=80):
    """``capture`` from the last rows of the same query: ``(captured, rows)``. [daveey]

    ``prev`` and ``changed`` (task ids from ``kanban_task_change.changed_since`` in this same read transaction) take
    ``board_read.materialize``'s delta, exactly as the legacy route's ``board_rows.incremental`` does: displayed
    and changed cards re-read by key instead of every row of the board. Each row step releases the GIL, so in a
    contended process (the hub dashboard backend) a full read of the hub's board took minutes; the delta reads a
    few hundred. ``rows`` is retained by the caller for the next capture and never mutated.
    """
    if not conn.in_transaction:
        raise ValueError('board capture requires a caller-owned read transaction')
    observed_at = time.time()
    rows = board_read.materialize(conn, tenant, include_archived, workflow_template_id,
                                  current_step_key, done_limit, prev=prev, changed=changed)
    return capture_rows(rows, include_archived=include_archived, observed_at=observed_at), rows


def capture_rows(rows, *, include_archived, observed_at):
    """Detach related-row materialization before publishing any owner input."""
    diagnostics = board_read.diagnostics_from_inputs(rows['diag_inputs'])
    ages = {}
    for task, _fields, _extra in rows['cards']:
        try:
            ages[task.id] = kanban_db.task_age(task)
        except Exception:  # health: allow BLE001 -- preserve canonical malformed age fallback
            ages[task.id] = {'created_age_seconds': None, 'started_age_seconds': None,
                             'time_to_complete_seconds': None}
    cards = []
    # [daveey] Scheduled owner-device waits are told from the park history, which the detached rows don't carry:
    # keep the canonical verdict computed from the history captured here (bounded: one bool per scheduled card).
    events_by_task = (rows['diag_inputs'] or (None, {}))[1] or {}
    needs_you = {fields['id']: board_needs_you({**fields, **extra}, events_by_task.get(fields['id'], ()))
                 for _task, fields, extra in rows['cards'] if fields.get('status') == 'scheduled'}
    for _task, fields, extra in rows['cards']:
        fields = dict(fields)
        board_read.preview_list_body(fields)  # idempotent canonical preview before bounded input publication
        cards.append((fields, extra))
    return {
        'rows': {'cards': cards,
                 'done_total': rows['done_total'], 'tenants': rows['tenants'],
                 'latest_event_id': rows['latest_event_id']},
        'include_archived': include_archived, 'diagnostics_per_task': diagnostics,
        'ages': ages, 'needs_you': needs_you,
        'assignees': sorted(set(kanban_db.list_profiles_on_disk()) | rows['task_assignees']),
        'now': int(time.time()), 'observed_at': observed_at,
    }


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def project(captured):
    """Thaw frozen inputs once; no SQL, discovery, diagnostics or clock reads."""
    value = _plain(captured)
    return board_read.project_fields(value['rows'], value['include_archived'],
                                    diagnostics_per_task=value['diagnostics_per_task'],
                                    ages=value['ages'], assignees=value['assignees'], now=value['now'],
                                    needs_you_by_task=value.get('needs_you'))
