"""Stranded-card report for the Aurora Control Plane board: complete canonical census or a loud failure. [daveey]

After the Aurora cutover the legacy ``kanban.db`` is not canonical: a pool worker's file is empty and the hub's is
stale. Reading it here reported ``total_nonterminal=0`` as if the board were clean. When Aurora is enabled (or
signalled by its env/config but the adapter is missing) the report reads ``/v1/cards`` and proves completeness
against the control plane's own ``/v1/metrics`` counts, or raises ``AuroraCensusError``; it never falls back.

Read-only: no card writes, no releases, no backfill. Rows reuse ``kanban_actionability.project`` over facts the
Aurora card record carries; anything the record cannot show stays explicit ``UNKNOWN``.
"""
from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
import re
import time
from typing import Any, Mapping

from hermes_cli.stranded.projection import NONTERMINAL, owner, positive_time, project

TERMINAL = frozenset({'done', 'archived', 'cancelled'})
PAGE_LIMIT = 500  # /v1/cards hard cap; it has no cursor, so a full page means the census may be partial
UNKNOWN = 'UNKNOWN'
# The control plane's own extractor (owning_session._SCHEDULED_UNTIL_RE): a timestamp, never trailing punctuation.
_SCHEDULED_UNTIL = re.compile(
    r'SCHEDULED_UNTIL=([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)')


class AuroraCensusError(RuntimeError):
    """A complete canonical census could not be proven."""


def _epoch(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return positive_time(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return positive_time(parsed.timestamp())


def _metric_counts(client, lane: str | None) -> Counter:
    metrics = client.metrics()
    if lane is None:
        raw = metrics.get('cards_by_status')
        if not isinstance(raw, dict):
            raise AuroraCensusError('Aurora /v1/metrics has no cards_by_status; cannot prove a complete census')
        items = list(raw.items())
    else:
        raw = metrics.get('open_cards_by_lane')
        if not isinstance(raw, list):
            raise AuroraCensusError('Aurora /v1/metrics has no open_cards_by_lane; cannot prove a complete census')
        items = [(r.get('status'), r.get('count')) for r in raw if isinstance(r, dict) and r.get('lane') == lane]
    counts = Counter()
    for status, count in items:
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise AuroraCensusError(f'Aurora /v1/metrics count for {status!r} is malformed: {count!r}')
        if status in TERMINAL:
            continue
        if status not in NONTERMINAL:
            raise AuroraCensusError(f'Aurora reports {count} card(s) in unclassified status {status!r}')
        if count:
            counts[status] += count
    return counts


def census(client, *, lane: str | None = None, attempts: int = 3) -> tuple[dict[str, dict], Counter]:
    """Every nonterminal Aurora card, listed per status and matched against /v1/metrics before and after."""
    last = None
    for _ in range(attempts):
        before = _metric_counts(client, lane)
        cards: dict[str, dict] = {}
        for status in NONTERMINAL:
            batch = client.list_cards(status=status, lane=lane, limit=PAGE_LIMIT)
            if len(batch) >= PAGE_LIMIT:
                raise AuroraCensusError(f'Aurora returned {len(batch)} {status} cards, the unpaginated API limit; '
                                        'the census would be partial')
            for card in batch:
                cid = card.get('id') if isinstance(card, dict) else None
                if not isinstance(cid, str) or not cid or card.get('status') != status:
                    raise AuroraCensusError(f'Aurora returned a malformed {status} card: {str(card)[:200]}')
                if lane is not None and card.get('lane') != lane:
                    raise AuroraCensusError(f'Aurora returned {cid} from lane {card.get("lane")!r} for lane {lane!r}')
                cards[cid] = card
        listed = Counter(c['status'] for c in cards.values())
        after = _metric_counts(client, lane)
        if before == listed == after:
            return cards, after
        last = (dict(before), dict(listed), dict(after))
    raise AuroraCensusError(f'Aurora census did not converge after {attempts} attempts '
                            f'(metrics before, listed, metrics after): {last}')


def _wake_at(meta: Mapping[str, Any], card: Mapping[str, Any] | None = None) -> int | None:
    if card is not None:
        from hermes_cli.aurora_structural import _iter_active_card_waits, extract_structured_card_wait

        sw = extract_structured_card_wait(card, meta)
        if isinstance(sw, Mapping):
            wake = _epoch(sw.get('wake_deadline_at') or sw.get('deadline_at'))
            if wake:
                return wake
        active_wakes = [
            w
            for w in (
                _epoch(item.get('wake_deadline_at') or item.get('deadline_at'))
                for item in _iter_active_card_waits(card)
            )
            if w is not None
        ]
        if active_wakes:
            return min(active_wakes)
    wake = _epoch(meta.get('scheduled_until'))
    if wake:
        return wake
    match = _SCHEDULED_UNTIL.search(str(meta.get('schedule_reason') or ''))
    return _epoch(match.group(1)) if match else None


_REF_AWAITING_MAP: dict[str, tuple[str, tuple[str, ...]]] = {
    'card': ('card', ('target_card_id', 'target')),
    'card_state': ('card', ('target_card_id', 'target')),
    'card_comment': ('card', ('target_card_id', 'target')),
    'ci': ('ci', ('target',)),
    'github_pr_checks': ('ci', ('target',)),
    'github_run': ('ci', ('target',)),
    'merge_queue': ('ci', ('target',)),
    'deploy': ('deploy', ('target',)),
    'release_sha': ('deploy', ('target',)),
    'git_ancestor': ('deploy', ('target',)),
    'named_probe': ('external', ('target', 'probe_name')),
    'resource': ('resource', ('target',)),
}


def _first_nonempty(sw: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = str(sw.get(key) or '').strip()
        if val:
            return val
    return ''


def _awaiting_clock(sw: Mapping[str, Any], *, why: str | None, wake: int | None) -> dict[str, Any] | None:
    pred = sw.get('predicate') if isinstance(sw.get('predicate'), Mapping) else {}
    pred_aw = pred.get('awaiting') if not sw.get('clock_only') and isinstance(pred.get('awaiting'), Mapping) else None
    if pred_aw and isinstance(pred_aw.get('kind'), str):
        cand: dict[str, Any] = {
            'kind': str(pred_aw['kind']).strip().lower(),
            'why': ' '.join(str(pred_aw.get('why') or why or '').split()) or None,
        }
        if isinstance(pred_aw.get('ref'), str) and pred_aw['ref'].strip():
            cand['ref'] = pred_aw['ref'].strip()
        from hermes_cli.stranded.projection import valid_awaiting

        if valid_awaiting(cand):
            return cand
    return {'kind': 'clock', 'why': why} if wake else None


def _awaiting_external(sw: Mapping[str, Any], *, why: str | None, wake: int | None) -> dict[str, Any] | None:
    ref = _first_nonempty(sw, ('target',))
    if ref:
        return {'kind': 'external', 'ref': ref, 'why': why}
    if why:
        return {'kind': 'external', 'why': why}
    return {'kind': 'clock', 'why': why} if wake else None


def _awaiting_chat(_sw: Mapping[str, Any], *, why: str | None, wake: int | None) -> dict[str, Any] | None:
    if why:
        return {'kind': 'chat', 'why': why}
    return {'kind': 'clock', 'why': why} if wake else None


_AWAITING_SPECIAL_HANDLERS = {
    'clock': _awaiting_clock,
    'timer': _awaiting_clock,
    'external': _awaiting_external,
    'chat': _awaiting_chat,
}


def _structured_awaiting(
    sw: Mapping[str, Any],
    *,
    why: str | None,
    wake: int | None,
) -> dict[str, Any] | None:
    sw_kind = str(sw.get('kind') or '').strip().lower()
    mapped = _REF_AWAITING_MAP.get(sw_kind)
    if mapped is not None:
        aw_kind, ref_keys = mapped
        ref = _first_nonempty(sw, ref_keys)
        if ref:
            return {'kind': aw_kind, 'ref': ref, 'why': why}
        return {'kind': 'clock', 'why': why} if wake else None
    handler = _AWAITING_SPECIAL_HANDLERS.get(sw_kind)
    if handler is not None:
        return handler(sw, why=why, wake=wake)
    return {'kind': 'clock', 'why': why} if wake else None


def _dependencies(client, card: dict, cards: dict[str, dict], cache: dict) -> tuple[list[dict], bool]:
    """Open parents of one card, from the card's own detail; a missing parent stays UNKNOWN, never satisfied."""
    unmet = card.get('unmet_dependencies')
    if not unmet and card.get('block_kind') != 'dependency':
        return [], False
    detail = client.get_card(card['id'])
    parents = detail.get('dependencies')
    if not isinstance(parents, list) or not all(isinstance(p, str) for p in parents):
        return [], True
    from hermes_cli.aurora_kanban import AuroraKanbanError
    deps, unknown = [], False
    for pid in parents:
        parent = cards.get(pid)
        if parent is None:
            if pid not in cache:
                try:
                    cache[pid] = (client.get_card(pid).get('card') or {})
                except AuroraKanbanError as exc:
                    if exc.status != 404:
                        raise
                    cache[pid] = None
            parent = cache[pid]
        if parent is None or not isinstance(parent.get('status'), str):
            deps.append({'task_id': pid, 'status': None, 'owner': owner(None), 'evidence_state': 'unknown',
                         'trigger': f'Recover authoritative parent evidence for {pid} (absent from Aurora)'})
            unknown = True
            continue
        if parent['status'] in TERMINAL:
            continue
        step = parent.get('blocking_question')
        deps.append({'task_id': pid, 'status': parent['status'], 'owner': owner(parent.get('assignee')),
                     'restricted': False, 'administrative_owner': owner(parent.get('assignee')),
                     'evidence_state': 'known',
                     'trigger': f'{pid}: {step}' if isinstance(step, str) and step.strip() else
                     f'{pid}: accountable owner completes its acceptance'})
    if isinstance(unmet, int) and unmet and not deps:
        unknown = True  # Aurora counts an unmet parent the detail does not show as open
    return deps, unknown


def facts(card: dict, *, deps: list[dict], deps_unknown: bool, now: int) -> dict:
    raw_meta = card.get('metadata')
    meta: dict = raw_meta if isinstance(raw_meta, dict) else {}
    status = card['status']
    task = {'id': card['id'], 'status': status, 'assignee': card.get('assignee') or None,
            'created_at': _epoch(card.get('created_at'))}
    out: dict[str, Any] = {'task': task, 'source_refs': [f"aurora:/v1/cards/{card['id']}"],
                           'source_at': task['created_at'], 'dependencies': deps}
    from hermes_cli.aurora_actionability_stamp import read as stamped_deadline
    deadline = stamped_deadline(card, meta)  # written once by the park itself; never inferred here
    if deadline:
        out['deadline_at'] = deadline
    if not task['assignee'] and isinstance(card.get('owning_session_id'), str) and card['owning_session_id']:
        out['administrative_owner'] = {'kind': 'owning_session', 'refs': [card['owning_session_id']]}
    question = card.get('blocking_question')
    if status in ('blocked', 'triage') and isinstance(question, str) and question.strip():
        out['human_step'] = ' '.join(question.split())
    if status == 'scheduled':
        from hermes_cli.aurora_structural import extract_card_wake_check, extract_structured_card_wait

        sw = extract_structured_card_wait(card, meta)
        wake = _wake_at(meta, card=card)
        out['wake_at'] = wake
        sw_note = sw.get('note') if isinstance(sw, Mapping) else None
        why = ' '.join(str(sw_note or meta.get('schedule_reason') or '').split()) or None
        awaiting = _structured_awaiting(sw, why=why, wake=wake) if isinstance(sw, Mapping) else None
        if awaiting is not None:
            out['awaiting'] = awaiting
        else:
            on_card = meta.get('wake_on_card')
            if isinstance(on_card, dict) and isinstance(on_card.get('card_id'), str) and on_card['card_id']:
                out['awaiting'] = {'kind': 'card', 'ref': on_card['card_id'], 'why': why}
            elif wake:
                out['awaiting'] = {'kind': 'clock', 'why': why}
        probe = extract_card_wake_check(card, meta)
        if probe:
            out['probe'] = probe.strip()
    if status == 'running':
        lease = _epoch(card.get('lease_expires_at'))
        out['run_evidence_known'] = True
        if card.get('current_run_id') and card.get('lease_owner') and lease and lease > now:
            out['run'] = {'status': 'running', 'ended_at': None}
    if deps_unknown:
        out['unknown'] = True
    from hermes_cli.stranded.recorded import recorded
    contract = recorded(card)  # an owner-recorded obligation still bound to this park [daveey]
    if contract:
        out['recorded_deadline_at'] = contract['deadline_at']
        out['source_refs'].append(f"aurora:/v1/cards/{card['id']}#actionability_contract={contract['op_id']}")
    return out


def _summary(row: dict) -> dict:
    refs = (row.get('owner') or {}).get('refs') or []
    blocker = row.get('blocker') or {}
    esc = row.get('escalation') or {}
    deadline = esc.get('at') or (esc.get('state') if esc.get('state') in ('not_required', 'not_applicable') else None)
    return {'owner': ', '.join(refs) or UNKNOWN,
            'next_action': row.get('action') or UNKNOWN,
            'instruction': row.get('instruction') or UNKNOWN,
            'blocker': blocker.get('prerequisite') or ('none' if row.get('action') == 'execute_current_scope'
                                                       else UNKNOWN),
            'trigger': blocker.get('trigger') or row.get('instruction') or UNKNOWN,
            'deadline': deadline or UNKNOWN}


def report(client, *, limit: int = 100, after: str = '', lane: str | None = None, now: int | None = None) -> dict:
    """Same shape as the SQLite report, plus the Aurora completeness proof. Counts cover the whole census."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError('limit must be between 1 and 1000')
    try:
        return _report(client, limit=limit, after=after, lane=lane, now=now)
    except AuroraCensusError:
        raise
    except (RuntimeError, OSError, KeyError, TypeError, AttributeError, ValueError) as exc:
        # AuroraKanbanError (HTTP/transport) is a RuntimeError; a malformed payload surfaces as the others.
        raise AuroraCensusError(f'{type(exc).__name__}: {exc}') from exc


def _report(client, *, limit: int, after: str, lane: str | None, now: int | None) -> dict:
    now = int(time.time()) if now is None else int(now)
    cards, counts = census(client, lane=lane)
    rows, violations, unknown, flagged, more, cache = [], 0, 0, 0, False, {}
    for cid in sorted(cards):
        card = cards[cid]
        deps, deps_unknown = _dependencies(client, card, cards, cache)
        row = project(facts(card, deps=deps, deps_unknown=deps_unknown, now=now), now=now)
        row['source'] = 'aurora'
        row['summary'] = _summary(row)
        violations += bool(row['violations'])
        unknown += row['evidence_state'] == 'unknown'
        flagged += bool(row['violations']) or row['evidence_state'] == 'unknown'
        if cid > after:
            if len(rows) < limit:
                rows.append(row)
            else:
                more = True
    total = sum(counts.values())
    if len(cards) != total:
        raise AuroraCensusError(f'scanned {len(cards)} cards but Aurora reports {total} nonterminal')
    return {'version': 1, 'source': 'aurora', 'board': lane or 'default', 'observed_at': now,
            'control_plane_url': getattr(client, 'base_url', None),
            'aurora_nonterminal_count': total, 'census_complete': True,
            'total_nonterminal': len(cards), 'scanned_count': len(cards),
            'known_violation_count': violations, 'unknown_count': unknown, 'flagged_count': flagged,
            'per_status': dict(counts), 'returned_count': len(rows), 'has_more': more,
            'next_after': rows[-1]['task_id'] if more and rows else None, 'rows': rows,
            'read_only': True, 'admission_authority': False}
