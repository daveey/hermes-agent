"""Validate existing Aurora obligation evidence without mutation machinery."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

KEY = "actionability_contract"
TERMINAL = frozenset({"done", "archived", "cancelled"})
REVISION_BOUND = frozenset({"triage", "review", "todo", "ready", "running", "scheduled", "blocked"})


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _epoch(value: Any) -> int | None:
    from hermes_cli.stranded.census import _epoch as parse
    return parse(value)


def _scheduled_wait_facts(card: Mapping[str, Any], meta: Mapping[str, Any]) -> Any:
    from hermes_cli.aurora_structural import extract_card_wake_check, extract_structured_card_wait

    sw = extract_structured_card_wait(card, meta)
    legacy = {key: meta.get(key) for key in ('schedule_reason', 'wake_on_card', 'wake_check')}
    if sw is None:
        return json.loads(canonical(legacy))
    return json.loads(canonical({
        'wait': sw,
        'wake_check': extract_card_wake_check(card, meta) or None,
        'legacy': legacy,
    }))


def bound_facts(card: Mapping[str, Any]) -> dict:
    """What a contract is recorded for; a later park, reassignment or new wake is another episode."""
    raw = card.get('metadata')
    meta: Mapping[str, Any] = raw if isinstance(raw, dict) else {}
    from hermes_cli.stranded.census import _wake_at
    return {'status': card.get('status'), 'assignee': card.get('assignee') or None,
            'owning_session_id': card.get('owning_session_id') or None,
            # Aurora has no authoritative episode token across these statuses. Scheduled
            # wakes can repeat; blocked clocks can be absent or share a parsed second, and
            # blocker-only edits preserve them. Bind the revision conservatively: any later
            # PATCH (including blocker edits and wake observations) needs a fresh
            # owner preview, whereas comments and unchanged-snapshot replays remain valid.
            'episode_revision': card.get('version') if card.get('status') in REVISION_BOUND else None,
            'scheduled_until': _wake_at(meta, card=card) if card.get('status') == 'scheduled' else None,
            'scheduled_wait': _scheduled_wait_facts(card, meta) if card.get('status') == 'scheduled' else None,
            'blocked_at': _epoch(card.get('blocked_at')) if card.get('status') == 'blocked' else None}


def current_owner(card: Mapping[str, Any]) -> dict | None:
    """The card's existing accountable owner, exactly as the census names it; never a new one."""
    if card.get('assignee'):
        return {'kind': 'assignee', 'refs': [card['assignee']]}
    if isinstance(card.get('owning_session_id'), str) and card['owning_session_id']:
        return {'kind': 'owning_session', 'refs': [card['owning_session_id']]}
    return None


def recorded(card: Mapping[str, Any]) -> dict | None:
    """The card's recorded contract when it still binds the card's current facts, else None."""
    if card.get('status') in TERMINAL:
        return None
    raw = card.get('metadata')
    meta: Mapping[str, Any] = raw if isinstance(raw, dict) else {}
    record = meta.get(KEY)
    if not isinstance(record, dict) or record.get('version') != 1 or record.get('task_id') != card.get('id'):
        return None
    deadline = record.get('deadline_at')
    if isinstance(deadline, bool) or not isinstance(deadline, int) or deadline <= 0:
        return None
    facts = bound_facts(card)
    if card.get('status') in REVISION_BOUND:
        if type(card.get('version')) is not int:
            return None
        # Applying the contract increments the version exactly once under expected_version CAS.
        # Any further revision is conservatively a new snapshot, not this contract. Comments do
        # not increment the card revision, so discussion and escalation replay remain valid.
        facts['episode_revision'] = card['version'] - 1
    if record.get('facts') != facts or record.get('owner') != current_owner(card):
        return None
    request = record.get('request')
    if not isinstance(request, dict) or digest(canonical(request)) != record.get('request_sha256'):
        return None
    if any(record.get(key) != request.get(key) for key in ('task_id', 'facts', 'owner', 'deadline_at')):
        return None
    return record
