"""Typed subagent lifecycle beside the existing coordination facets."""
import time
from dataclasses import replace

from ..authority.subagents import SubagentState
from ._subagents import AuroraSubagents, _edit, _owed, _record


class AuroraCoordination(AuroraSubagents):
    def __init__(self, ctx, ancillary):
        super().__init__(ctx)
        self._ctx = ctx
        self._ancillary = ancillary

    def __getattr__(self, name):
        return getattr(self._ancillary, name)

    def recover_abandoned_delegations(self, *, recoveries, subagent_recoveries=(), limits=None):
        for recovery in subagent_recoveries:
            observed = self.get_subagent(subagent_id=recovery.subagent_id)
            if (observed is not None and observed.state in (SubagentState.RUNNING, SubagentState.CLAIMED)
                    and (observed.owner_pid, observed.owner_started_at) == (recovery.owner_pid, recovery.owner_started_at)):
                self.put_subagent(subagent_id=recovery.subagent_id, write=recovery.write, expected=observed, limits=limits)
        if not recoveries:
            return 0
        return self._ancillary.recover_abandoned_delegations(recoveries=recoveries)

    def supersede_subagents_for_session(self, *, note, session_key='', origin_ui_session_id='',
                                       parent_session_id='', promised_only=False):
        selectors = tuple((key, value) for key, value in (
            ('origin_session', session_key), ('origin_ui_session_id', origin_ui_session_id),
            ('parent_session_id', parent_session_id)) if value)
        if not selectors:
            return 0
        at = time.time()
        def transition(record):
            if record is None or not (
                    record.state in (SubagentState.RESUMABLE, SubagentState.CLAIMED)
                    or record.state == SubagentState.EXPIRED and _owed(record)):
                return None, 0
            unit = record.document.get('unit_id')
            if unit is None:
                return None, 0
            route = self._ancillary.get_delegation_route(delegation_id=unit)
            if route is None or not any(getattr(route, key) == value for key, value in selectors):
                return None, 0
            if record.state == SubagentState.EXPIRED and _owed(record):
                return replace(_edit(record, auto_note=note, auto_promised=False), updated_at=at), 1
            if record.state == SubagentState.CLAIMED and record.document.get('auto_claim') is None:
                return replace(_edit(record, auto_cancel={'state': 'superseded', 'note': note}), updated_at=at), 1
            if (record.state == SubagentState.RESUMABLE and (not promised_only or _owed(record))
                    or record.state == SubagentState.CLAIMED):
                return self._superseded(record, note, at), 1
            return None, 0
        # Reuse complete list observations, not a second HTTP GET per candidate.
        # Full-document/status predicates still fence every write; a conflict
        # re-reads and re-evaluates both the candidate and its route.
        count = 0
        for row in self._subagents.list():
            record = _record(row)
            if (record.state in (SubagentState.RESUMABLE, SubagentState.CLAIMED)
                    or record.state == SubagentState.EXPIRED and _owed(record)):
                count += self._change_observed(record.subagent_id, transition, row)
        return count