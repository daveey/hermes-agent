"""Pure ledger rows shared by delegation recovery and subagent transitions."""
from __future__ import annotations

import json
import re
from typing import Any

from ...authority.subagents import SUBAGENT_EXPIRED_RETENTION_SECONDS, SubagentLimits, SubagentRecord, SubagentState, SubagentWrite
from .json_extract import extract
from .json_numeric import json_number, real_text
from .transaction import GraphSnapshot


def rows(state: GraphSnapshot) -> list[dict[str, Any]]:
    return state.ledger['subagents']


def find(state: GraphSnapshot, sid: str) -> dict[str, Any] | None:
    return next((r for r in rows(state) if r['subagent_id'] == sid), None)


def record(row: dict[str, Any] | None) -> SubagentRecord | None:
    if row is None:
        return None
    return SubagentRecord(subagent_id=row['subagent_id'], state=SubagentState(row['state']), pinned=bool(row['pinned']),
        stop_cause=row['stop_cause'], owner_pid=row['owner_pid'], owner_started_at=row['owner_started_at'],
        document=json.loads(row['record_json'] or '{}'), created_at=row['created_at'], updated_at=row['updated_at'],
        expires_at=row['expires_at'])


def numeric(value: str) -> int | float:
    match = re.match(r'[ \t\n\r\v\f]*([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)', value)
    if match is None:
        return 0
    text = match[1]
    if not any(c in text for c in '.eE'):
        # Normalize only integer syntax; retain the source decimal converter's
        # 19-significant-digit truncation, not Python float's other rounding.
        sign = '-' if text.startswith('-') else ''
        text = sign + (text.lstrip('+-').lstrip('0') or '0')
    number = json_number(text.lstrip('+'))
    # AtoF stops successfully at NUL; Atoi64 checks the full stored length.
    # This differs from an ordinary junk suffix, which can remain INTEGER.
    if type(number) is int and value[match.end():].lstrip(' \t\n\r\v\f').startswith('\x00'):
        return float(number)
    return number


def truth(value: Any) -> bool:
    # SQLite boolean coercion of JSON-extracted values is numeric, not Python
    # container/string truth. In particular the string 'false' is false.
    return numeric(value) != 0 if isinstance(value, str) else value is not None and value != 0


def text_affinity(value):
    if isinstance(value, float):
        return real_text(value)
    return str(int(value)) if isinstance(value, int) else value


def real_affinity(value):
    if isinstance(value, str) and re.fullmatch(r'[ \t\n\r\v\f]*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[ \t\n\r\v\f]*', value):
        return float(value)
    return value


def owed(row: dict[str, Any]) -> bool:
    return truth(extract(row['record_json'], 'auto_promised')) and extract(row['record_json'], 'auto_gave_up') is None


def upsert(state: GraphSnapshot, sid: str, write: SubagentWrite, now: float) -> None:
    old = find(state, sid)
    document = {k: v for k, v in write.document.items() if k not in ('state', 'stop_cause', 'auto_claim', 'auto_cancel')}
    value = dict(subagent_id=sid, state=SubagentState(write.state).value, pinned=int(write.pinned), stop_cause=write.stop_cause,
        owner_pid=write.owner_pid, owner_started_at=write.owner_started_at,
        record_json=json.dumps(document, ensure_ascii=False, default=str),
        created_at=now if old is None else old['created_at'], updated_at=now, expires_at=write.expires_at)
    if old is None:
        rows(state).append(value)
    else:
        old.update(value)


def apply_limits(state: GraphSnapshot, limits: SubagentLimits, now: float) -> None:
    for row in rows(state):
        if (row['expires_at'] is not None and row['expires_at'] <= now
                and row['state'] in ('resumable', 'completed', 'stopped', 'superseded')):
            row.update(pinned=0, state='expired')
    cutoff = now-SUBAGENT_EXPIRED_RETENTION_SECONDS-limits.ttl_hours*3600
    rows(state)[:] = [r for r in rows(state) if not (r['state'] == 'expired' and r['updated_at'] < cutoff and not owed(r))]
    pins = sorted((r for r in rows(state) if r['pinned'] == 1), key=lambda r: r['updated_at'], reverse=True)
    retained = {r['subagent_id'] for r in pins[:max(limits.max_resumable, 0)]}
    for row in pins:
        if row['subagent_id'] not in retained:
            row['pinned'] = 0


def recover(state: GraphSnapshot, recoveries, limits: SubagentLimits | None, now: float) -> None:
    for recovery in recoveries:
        old = find(state, recovery.subagent_id)
        if (old is None or old['state'] not in ('running', 'claimed')
                or (old['owner_pid'], old['owner_started_at']) != (recovery.owner_pid, recovery.owner_started_at)):
            continue
        upsert(state, recovery.subagent_id, recovery.write, now)
        if limits is not None:
            apply_limits(state, limits, now)
