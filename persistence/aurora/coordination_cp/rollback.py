"""Bounded retained-owner maintenance beside rollback execution, never a cutover."""
from __future__ import annotations


# Only these display/maintenance entry points use retained physical ownership.
# In particular create/create_exclusive, get, configuration and execution remain
# on the rollback repository. Nested calls stay on the selected repository.
SCOPED_VERBS = {
    'sessions': frozenset({
        'list_sessions', 'search_sessions', 'search_by_id', 'summary', 'list_row',
        'count_sessions', 'count_by_source', 'count_at_least', 'count_empty',
        'list_recent_sessions',
    }),
    'maintenance': frozenset({'sweep_orphaned_sessions'}),
}


class RollbackRepository:
    """Select a maintenance handle at entry, without changing execution context.

    A refusal from the selected handle propagates; there is no label fallback.
    The existing PhysicalTransport still rejects any unported scoped route.
    """

    def __init__(self, legacy, scoped, verbs):
        self._legacy = legacy
        self._scoped = scoped
        self._verbs = verbs

    def __getattr__(self, name):
        return getattr(self._scoped if name in self._verbs else self._legacy, name)