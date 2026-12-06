"""Complete pure coordination repository, awaiting full backend assembly.

Every facet shares the same seven-domain ProfileTransaction, so callers may
compose reducers across original domains without separate HTTP commits. This
class has no physical path, local store facade, SQL callback hook or fallback.
"""
from __future__ import annotations

from .._base import Context
from .delegations import CPDelegations
from .hygiene import CPHygiene
from .obligations import CPObligations
from .profile_graph import ProfileTransaction
from .subagents import CPSubagents

__all__ = ['CPCoordination']


class CPCoordination(CPHygiene, CPObligations, CPDelegations, CPSubagents):
    def __init__(self, transaction: ProfileTransaction, ctx: Context | None = None) -> None:
        CPHygiene.__init__(self, transaction, ctx)
