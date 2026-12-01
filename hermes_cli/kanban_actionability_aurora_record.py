"""`record-actionability` on the Aurora board: an explicit owner-supplied obligation in card metadata. [daveey]

The SQLite path freezes an operator's obligation (owner, action, prerequisite, trigger, evidence, fixed deadline)
and confirms it through home custody. Aurora has no such custody, so the same request JSON is frozen locally at
preview, written at apply into ``metadata.actionability_contract`` of the card, and read back by the stranded census
(``kanban_actionability_aurora.facts``) only while the card still has the status/owner/wake it was recorded for.

Nothing here invents a deadline, backfills, sweeps, releases a hold or retries work: every write is one explicit
operator/owner request for one card, and the contract carries ``execution_authority: false``.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any, Mapping

from hermes_cli.kanban_actionability_recovery import ACTIONS, _text

KEY = 'actionability_contract'
MARKER = '[actionability-escalation {op_id}]'
MAX_AHEAD_S = 14 * 86400  # the SQLite path's canonical 14-day bound
TERMINAL = frozenset({'done', 'archived', 'cancelled'})
REVISION_BOUND = frozenset({'triage', 'review', 'todo', 'ready', 'running', 'scheduled', 'blocked'})
_AGENT_ENV = ('HERMES_SESSION_KEY', 'HERMES_SESSION_ID', 'HERMES_SESSION_SOURCE', 'HERMES_RPC_SOCKET',
              'HERMES_KERNEL_SENTINEL')


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _epoch(value: Any) -> int | None:
    from hermes_cli.kanban_actionability_aurora import _epoch as parse
    return parse(value)


def bound_facts(card: Mapping[str, Any]) -> dict:
    """What a contract is recorded for; a later park, reassignment or new wake is another episode."""
    raw = card.get('metadata')
    meta: Mapping[str, Any] = raw if isinstance(raw, dict) else {}
    from hermes_cli.kanban_actionability_aurora import _wake_at
    return {'status': card.get('status'), 'assignee': card.get('assignee') or None,
            'owning_session_id': card.get('owning_session_id') or None,
            # Aurora has no authoritative episode token across these statuses. Scheduled
            # wakes can repeat; blocked clocks can be absent or share a parsed second, and
            # blocker-only edits preserve them. Bind the revision conservatively: any later
            # PATCH (including blocker edits and wake observations) needs a fresh
            # owner preview, whereas comments and unchanged-snapshot replays remain valid.
            'episode_revision': card.get('version') if card.get('status') in REVISION_BOUND else None,
            'scheduled_until': _wake_at(meta) if card.get('status') == 'scheduled' else None,
            'scheduled_wait': json.loads(canonical({key: meta.get(key) for key in
                               ('schedule_reason', 'wake_on_card', 'wake_check')}))
                              if card.get('status') == 'scheduled' else None,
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


def authorize(card: Mapping[str, Any], *, env: Mapping[str, str] | None = None,
              profile: str | None = None) -> None:
    """Operator shells pass; an agent caller must be the card's owning chat or its assignee profile.

    Worker descendants never reach here: ``kanban_command`` fences record-actionability for them."""
    env = os.environ if env is None else env
    if not any(env.get(name) for name in _AGENT_ENV):
        return
    session = (env.get('HERMES_SESSION_ID') or '').strip()
    owning = {card.get('owning_session_id'), card.get('managing_session_id'), card.get('session_id')} - {None, ''}
    if session and session in owning:
        return
    if profile is None:
        from hermes_cli.profiles import current_profile_name
        profile = current_profile_name('default')
    if card.get('assignee') and profile == card['assignee']:
        return
    raise PermissionError(f"not authorized for {card.get('id')}: caller is neither its owning chat, its assignee "
                          'profile, nor an operator shell')


def _store() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / 'kanban' / 'aurora-actionability'


def _card(client, task_id: str) -> dict:
    card = (client.get_card(task_id) or {}).get('card')
    if not isinstance(card, dict) or card.get('id') != task_id:
        raise ValueError(f'Aurora card {task_id} unavailable')
    return card


def _require_nonterminal(card: Mapping[str, Any]) -> None:
    if card.get('status') in TERMINAL:
        raise ValueError('terminal Aurora card cannot accept an actionability obligation or escalation')


def _write_snapshot(client, task_id: str) -> tuple[dict, dict]:
    """Refuse old servers before sending a mutation they could silently execute unfenced."""
    raw = client.get_card(task_id) or {}
    card = raw.get('card')
    if not isinstance(card, dict) or card.get('id') != task_id:
        raise ValueError(f'Aurora card {task_id} unavailable')
    authorize(card)
    _require_nonterminal(card)
    if raw.get('actionability_fence_version') != 1 or type(card.get('version')) is not int:
        raise ValueError('Aurora actionability fencing unavailable; upgrade the control plane before writing')
    return raw, card


def _ack(response: Mapping[str, Any]) -> None:
    if response.get('actionability_fence_version') != 1:
        raise ValueError('Aurora actionability fence not acknowledged; read the card before retrying')


def _request(card: Mapping[str, Any], obligation: Mapping[str, Any], now: int) -> dict:
    owner = current_owner(card)
    if owner is None or obligation.get('owner') != owner:
        raise ValueError(f'owner unavailable: require the card\'s existing owner exactly ({owner})')
    _text(owner['refs'][0], 512)
    if obligation.get('action') not in ACTIONS:
        raise ValueError('unsupported recovery action')
    for name in ('instruction', 'prerequisite', 'trigger'):
        _text(obligation.get(name), 1000)
    evidence = obligation.get('evidence')
    if not isinstance(evidence, list) or len(evidence) > 8:
        raise ValueError('invalid recovery evidence')
    for text in evidence:
        _text(text, 512)
    source = _epoch(card.get('created_at'))
    deadline = obligation.get('deadline_at')
    if (type(deadline) is not int or not source or not source < deadline <= now + MAX_AHEAD_S or source > now):
        raise ValueError('explicit fixed deadline must follow source clock and be within canonical 14-day bound')
    return {'version': 1, 'task_id': card['id'], 'facts': bound_facts(card), 'owner': owner,
            'action': obligation['action'], 'instruction': obligation['instruction'],
            'blocker': {'prerequisite': obligation['prerequisite'], 'trigger': obligation['trigger'],
                        'evidence': list(evidence)},
            'first_observed': source, 'deadline_at': deadline, 'execution_authority': False}


def preview(client, task_id: str, *, now: int | None = None, **obligation) -> dict:
    """Freeze one explicit request locally; nothing is written to the card."""
    now = int(time.time()) if now is None else now
    card = _card(client, task_id)
    authorize(card)
    _require_nonterminal(card)
    request = _request(card, obligation, now)
    raw = canonical(request)
    sha = digest(raw)
    op_id = 'aa-' + digest(task_id + ':' + raw)[:40]
    store = _store()
    store.mkdir(parents=True, exist_ok=True)
    path = store / f'{op_id}.json'
    frozen = {'op_id': op_id, 'request_sha256': sha, 'request': request}
    if path.exists():
        if json.loads(path.read_text(encoding='utf-8-sig')) != frozen:
            raise ValueError('recovery preview already frozen with different bytes')
    else:
        tmp = path.with_suffix('.tmp')
        tmp.write_text(canonical(frozen), encoding='utf-8')
        os.replace(tmp, path)
    return {'op_id': op_id, 'request_sha256': sha, 'request': request, 'state': 'previewed',
            'source': 'aurora', 'execution_authority': False, 'issued': False}


def _frozen(op_id: str, sha: str) -> dict:
    if not isinstance(op_id, str) or not op_id.startswith('aa-') or '/' in op_id or not isinstance(sha, str):
        raise ValueError('recovery preview unavailable')
    path = _store() / f'{op_id}.json'
    if not path.is_file():
        raise ValueError('recovery preview unavailable')
    frozen = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(frozen, dict):
        raise ValueError('recovery frozen preview must be an object')
    request = frozen.get('request')
    if (frozen.get('op_id') != op_id or frozen.get('request_sha256') != sha or not isinstance(request, dict)
            or digest(canonical(request)) != sha):
        raise ValueError('recovery frozen digest mismatch')
    return request


def apply(client, op_id: str, sha: str, *, now: int | None = None, actor: str = 'cli') -> dict:
    """Write the frozen contract onto the card; an identical recorded contract is a no-op replay."""
    request = _frozen(op_id, sha)
    _, card = _write_snapshot(client, request['task_id'])
    current = recorded(card)
    if current and current.get('op_id') == op_id and current.get('request_sha256') == sha:
        return {'op_id': op_id, 'request_sha256': sha, 'state': 'recorded', 'replayed': True,
                'execution_authority': False}
    if bound_facts(card) != request['facts'] or current_owner(card) != request['owner']:
        raise ValueError('recovery source changed; frozen preview is stale, no request issued')
    if current:
        raise ValueError(f"a different contract {current.get('op_id')} is recorded for this park; "
                         'it stays until the card changes')
    record = {'version': 1, 'op_id': op_id, 'request_sha256': sha, 'request': request,
              'task_id': request['task_id'], 'facts': request['facts'], 'owner': request['owner'],
              'deadline_at': request['deadline_at'],
              'recorded_at': int(time.time()) if now is None else now, 'execution_authority': False}
    response = client.update_card(request['task_id'], {'metadata': {KEY: record}, 'actor': actor,
                                                       'expected_version': card['version']})
    _ack(response)
    back = recorded(_card(client, request['task_id']))
    if not back or back.get('op_id') != op_id:
        raise ValueError('contract write was not read back; replay apply with the same op_id')
    return {'op_id': op_id, 'request_sha256': sha, 'state': 'recorded', 'replayed': False,
            'execution_authority': False}


def escalate(client, op_id: str, sha: str, *, now: int | None = None, actor: str = 'cli') -> dict:
    """Overdue reconsideration: one comment to the recorded owner, once per op_id. No release, no retry."""
    now = int(time.time()) if now is None else now
    request = _frozen(op_id, sha)
    task_id = request['task_id']
    raw, card = _write_snapshot(client, task_id)
    current = recorded(card)
    if not current or current.get('op_id') != op_id or current.get('request_sha256') != sha:
        raise ValueError('recovery contract must be recorded on the card before escalation')
    if now < current['deadline_at']:
        raise ValueError(f"escalation not due until {current['deadline_at']}")
    marker = MARKER.format(op_id=op_id)
    comments = raw.get('comments') or []
    if any(marker in str((c or {}).get('body') or '') for c in comments if isinstance(c, dict)):
        return {'op_id': op_id, 'state': 'escalated', 'replayed': True, 'execution_authority': False}
    owner = ', '.join(request['owner']['refs'])
    blocker = request['blocker']
    body = (f"{marker} Escalation to {request['owner']['kind']} {owner}: the recorded deadline "
            f"{current['deadline_at']} has passed.\nAction: {request['action']}: {request['instruction']}\n"
            f"Waiting on: {blocker['prerequisite']}\nTrigger: {blocker['trigger']}\n"
            'Record a new deadline or re-park the card; this notice releases nothing and retries nothing.')
    response = client.add_comment(task_id, body, author=actor, idempotency_key='actionability:' + op_id,
                                  expected_version=card['version'])
    _ack(response)
    comments = (client.get_card(task_id) or {}).get('comments') or []
    if not any(isinstance(c, dict) and c.get('body') == body for c in comments):
        raise ValueError('escalation was not read back; replay with the same op_id')
    return {'op_id': op_id, 'state': 'escalated', 'replayed': response.get('replayed') is True,
            'owner': request['owner'],
            'execution_authority': False}
