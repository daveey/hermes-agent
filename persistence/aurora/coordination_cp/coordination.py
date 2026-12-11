"""Coordination facets with explicit original-domain transaction boundaries.

Ledger-only and obligation-only operations can use their existing independent
CAS endpoints. Cross-domain hygiene/lease/handoff reducers keep the profile cut.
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
    def __init__(
        self,
        transaction: ProfileTransaction,
        ctx: Context | None = None,
        *,
        ledger=None,
        gateway=None,
        remote_ctx: Context | None = None,
    ) -> None:
        CPHygiene.__init__(self, transaction, ctx, remote_ctx=remote_ctx)
        self._ledger_transaction = transaction if ledger is None else ledger
        self._gateway_transaction = transaction if gateway is None else gateway
