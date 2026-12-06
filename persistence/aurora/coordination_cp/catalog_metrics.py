"""Physical catalogue metrics over one authenticated, owner/readiness-fenced cut.

The source messages include inactive, compacted and orphan rows. Counters and
prompt projections are not substitutes for these original cells. No SQLite,
local fallback, cache, second HTTP read or retry participates in this path.
"""
from __future__ import annotations

from collections import Counter

from ...conversation.sessions import SessionCwdUsage
from ...core.identity import SessionId
from .._worker_graph_rows import bad
from .original_cells import scalar
from .original_compression import _order
from .session_hydration import HydratedSessionRecords
from .subagent_rows import text_affinity


class CatalogMetrics:
    def __init__(self, ctx):
        cut = HydratedSessionRecords(ctx)
        self.rows = cut.rows
        self.counts = Counter()
        for message in cut.messages:
            if (type(message) is not dict or message.keys() != {'session_id', 'timestamp'}
                    or type(message['session_id']) is not str):
                raise bad()
            # Validate the complete selected cut, even for a zero-row metric.
            scalar(message['timestamp'])
            self.counts[message['session_id']] += 1

    def stored_prompts(self):
        # IS NOT NULL, not a resolved body/truthiness test. Missing hashes and
        # empty strings/BLOBs are retained source prompt references too.
        return sum(row['system_prompt_hash'] is not None or row['system_prompt'] is not None
                   for row in self.rows.values())

    def at_least(self, minimum):
        return len(self.rows) >= minimum

    def empty_candidate(self, session_id):
        row = self.rows.get(session_id)
        return (row is not None and row['title'] is None and not self.counts[session_id]
                and not any(child['parent_session_id'] == session_id for child in self.rows.values()))

    def empty_count(self):
        return sum(row['message_count'] == 0 and row['ended_at'] is not None and row['archived'] == 0
                   and not self.counts[row['id']] for row in self.rows.values())

    def first_started(self):
        values = [row['started_at'] for row in self.rows.values() if row['started_at'] is not None]
        return float(min(values, key=_order)) if values else None

    def longest(self):
        # The original SELECT id uses the covering TEXT primary-key index;
        # equal physical message counts therefore retain binary id ordering,
        # not source-row order, projected counts or newest activity.
        ids = sorted(self.rows)
        return SessionId(max(ids, key=lambda sid: self.counts[sid])) if ids else None

    def message_count(self):
        return sum(self.counts.values())

    def cwds(self, include_archived):
        groups = {}
        for row in self.rows.values():
            cwd = row['cwd']
            if cwd is None or not include_archived and row['archived'] != 0:
                continue
            # TRIM removes only U+0020 and casts BLOB/numeric input to TEXT;
            # the grouping/output keeps the original storage class and bytes.
            text = cwd.decode('utf-8', errors='replace') if isinstance(cwd, bytes) else text_affinity(cwd)
            if text.strip(' ') == '':
                continue
            key = _order(cwd)
            stamp = next((row[k] for k in ('ended_at', 'started_at') if row[k] is not None), 0)
            count, newest = groups.get(key, (0, stamp))
            groups[key] = (count + 1, max((newest, stamp), key=_order))
        return tuple(SessionCwdUsage(cwd=key[1], sessions=count, last_active=float(stamp or 0))
                     for key, (count, stamp) in sorted(groups.items()))
