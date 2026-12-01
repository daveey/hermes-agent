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
import importlib
import os
from pathlib import Path
import re
import time
from typing import Any

from hermes_cli.kanban_actionability import NONTERMINAL, owner, positive_time, project

TERMINAL = frozenset({'done', 'archived', 'cancelled'})
PAGE_LIMIT = 500  # /v1/cards hard cap; it has no cursor, so a full page means the census may be partial
UNKNOWN = 'UNKNOWN'
_TRUE = ('1', 'true', 'yes', 'on')
# The control plane's own extractor (owning_session._SCHEDULED_UNTIL_RE): a timestamp, never trailing punctuation.
_SCHEDULED_UNTIL = re.compile(
    r'SCHEDULED_UNTIL=([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)')
# The adapter defaults Aurora on when its env file carries any of these control-plane tokens.
_TOKENS = ('HERMES_CONTROL_PLANE_TOKEN', 'HERMES_CP_API_TOKEN', 'HERMES_AURORA_CP_TOKEN')


class AuroraCensusError(RuntimeError):
    """Aurora is the canonical board but a complete census could not be proven."""


_FLAG = 'HERMES_AURORA_KANBAN'
_PRIMARY = 'HERMES_AURORA_PRIMARY'


def _explicit_flag() -> str:
    # health: allow HX002 -- the Aurora adapter's existing selection flag (gateway systemd drop-in, worker env)
    return (os.environ.get(_FLAG) or '').strip()


def _primary_flag() -> str:
    # health: allow HX002 -- the Aurora adapter's existing primary-board flag
    return (os.environ.get(_PRIMARY) or '').strip()


def _env_file() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / 'aurora-cp.env'


def signalled() -> bool:
    """Aurora configured for this home, independent of the adapter module, by the adapter's own ``is_enabled``
    rule: explicit flag, a truthy primary flag, then the env file's flag, primary flag or control-plane token.

    One deliberate difference: an env file that exists but cannot be read counts as Aurora (the adapter silently
    treats it as absent), so a permissions fault refuses instead of reading the non-canonical board."""
    explicit = _explicit_flag()
    if explicit:
        return explicit.lower() in _TRUE
    if _primary_flag().lower() in _TRUE:
        return True
    try:
        lines = _env_file().read_text(encoding='utf-8-sig').splitlines()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    values: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if '=' not in line:  # a '#' comment yields a '#...' key, which matches no selection key
            continue
        key, _, value = line.partition('=')
        values[key.strip()] = value.strip().strip('\'"')
    flag = values.get(_FLAG, '').strip().lower()
    if flag:
        return flag in _TRUE
    if values.get(_PRIMARY, '').strip().lower() in _TRUE:
        return True
    return any(values.get(token) for token in _TOKENS)


def client_if_enabled():
    """The Aurora client when Aurora is the board, else None (legacy SQLite remains canonical).

    A configured host whose adapter cannot be imported raises instead of silently reading SQLite."""
    explicit = _explicit_flag()
    if explicit and explicit.lower() not in _TRUE:
        return None
    try:
        ak = importlib.import_module('hermes_cli.aurora_kanban')
    except ImportError as exc:
        if signalled():
            raise AuroraCensusError(f'Aurora is configured on this host but its adapter is unavailable ({exc})') from exc
        return None
    except (SyntaxError, NameError, AttributeError, TypeError, ValueError, OSError, RuntimeError) as exc:
        # A half-written or broken overlay: nobody can tell which board it would have chosen.
        raise AuroraCensusError(f'Aurora adapter failed to load ({type(exc).__name__}: {exc})') from exc
    try:
        if not (ak.is_enabled() or signalled()):
            return None
        return ak.AuroraKanbanClient()
    except (AttributeError, TypeError, ValueError, OSError, RuntimeError, KeyError) as exc:
        raise AuroraCensusError(f'Aurora adapter could not build a client ({type(exc).__name__}: {exc})') from exc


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


def _wake_at(meta: dict) -> int | None:
    wake = _epoch(meta.get('scheduled_until'))
    if wake:
        return wake
    match = _SCHEDULED_UNTIL.search(str(meta.get('schedule_reason') or ''))
    return _epoch(match.group(1)) if match else None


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
        wake = _wake_at(meta)
        out['wake_at'] = wake
        why = ' '.join(str(meta.get('schedule_reason') or '').split()) or None
        on_card = meta.get('wake_on_card')
        if isinstance(on_card, dict) and isinstance(on_card.get('card_id'), str) and on_card['card_id']:
            out['awaiting'] = {'kind': 'card', 'ref': on_card['card_id'], 'why': why}
        elif wake:
            out['awaiting'] = {'kind': 'clock', 'why': why}
        probe = meta.get('wake_check')
        if isinstance(probe, str) and probe.strip():
            out['probe'] = probe.strip()
    if status == 'running':
        lease = _epoch(card.get('lease_expires_at'))
        out['run_evidence_known'] = True
        if card.get('current_run_id') and card.get('lease_owner') and lease and lease > now:
            out['run'] = {'status': 'running', 'ended_at': None}
    if deps_unknown:
        out['unknown'] = True
    from hermes_cli.kanban_actionability_aurora_record import recorded
    contract = recorded(card)  # an owner-recorded obligation still bound to this park [daveey]
    if contract:
        out['deadline_at'] = max(out.get('deadline_at') or 0, contract['deadline_at'])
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
