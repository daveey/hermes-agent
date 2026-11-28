"""Semantic presentation boundaries, separate from local display-age ticks. [daveey]"""
import math

from hermes_session_state_panel_helpers import (
    DELIVERY_KINDS, HISTORICAL_DELIVERY_S,
    QUIET_S, STUCK_S, SPEND_ESCALATION_S, RECORDED_STALE_S,
    decision_recorded_at, key, number, obj, recorded, spend_review, wait_info,
)


def panel_deadlines(bundle, panel, now):
    """Consume classified views; never acquire evidence or repeat the classifier."""
    due = []
    for row in [*bundle['tasks'], *bundle['closure']]:
        view = panel['classified'].get(key(row), {})
        if view.get('reason') == 'source-stale' and view.get('parked'):
            due.append(row['synced_at'] + 301)
        if row.get('resolution') or row.get('stale') or row.get('partial_source_unknown'):
            continue
        if view.get('parked'):
            due.append(math.nextafter(bundle['computed_at'] + 60, math.inf))
            if view.get('wait_kind') in DELIVERY_KINDS:
                due.append(math.nextafter(bundle['computed_at'] + HISTORICAL_DELIVERY_S, math.inf))
        clock = wait_info(row, now, wire=True)
        if view.get('wait_kind') == 'clock':
            due.append(clock.get('next_change_at'))
        if view.get('reported'):
            due.extend(math.nextafter(at + ttl, math.inf) for at, ttl in
                       ((bundle['computed_at'], 60), (row['synced_at'], 300)))
        if view.get('section') == 'running':
            progress = number(row.get('activity_at')) or number(row.get('current_run_started_at'))
            if progress > 0:
                due.append(progress + QUIET_S)
                if row.get('status') == 'running':
                    due.append(progress + STUCK_S)
        diagnostic = obj(view.get('non_running_reason'))
        if diagnostic.get('freshness') == 'current':
            due.append(diagnostic.get('valid_until'))
        review = spend_review(row, bundle)
        if review and review['phase'] == 'escalated' and review['at'] > 0:
            due.append(review['at'] + SPEND_ESCALATION_S)
    for request in bundle['requests']:
        if recorded(request) and obj(request.get('delivery')).get('state') != 'delivering':
            at = decision_recorded_at(request)
            if at > 0:
                due.append(math.nextafter(at + RECORDED_STALE_S, math.inf))
    return [at for at in due if type(at) in (int, float) and math.isfinite(at) and at > now]
