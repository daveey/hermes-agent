"""Read-only spend admission on every executor, separate from home-owned triage. [daveey]"""
from __future__ import annotations


def claim_check(conn, task_id):
    """Prepare outside the write lock; the returned predicate rechecks in the claim transaction.

    The same accounting, per-card overrides and publication-owner exception as ``hold`` apply to
    local and foreign claims. Only home writes triage/notices. A PR observation is obtained outside
    the transaction and may spare only that same recognised publication on the transactional read.
    A newly exhausted budget without a preflight PR observation refuses until the next attempt.
    """
    from hermes_cli import kanban_spend_budget as budget
    from hermes_cli import kanban_spend_decision as decision
    from hermes_cli import kanban_spend_pr_owner as owner
    from hermes_cli.kanban_auto_replan import claim_refused as replan_refused

    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli import kanban_usage_disposition_eval as dispositions
    from hermes_cli.kanban_selfwork_exception import Refused

    # Configuration is prepared outside the board writer. A certificate arriving
    # after this read refuses this attempt, rather than gaining a cached waiver.
    home = None
    if dispositions.present(conn, task_id):
        try:
            home = dispositions.configured_home()
        except (ConfigBackendUnavailable, Refused):
            pass

    def refuse(reason):
        sync.defer_claim(task_id, reason, sync.ORIGIN_LOCAL)
        return True

    try:
        board = budget.limits()
    except ConfigBackendUnavailable:
        # A missing policy cannot authorize spending; do not crash the dispatcher either.
        return lambda: refuse("spend_policy_unavailable")
    from hermes_cli.kanban_usage_accounting import gate_policy
    mode, after = gate_policy()
    accounting_cfg = {"kanban": {"usage_accounting": {"mode": mode, "enforce_after": after}}}
    pr = None
    if not decision.pending(conn, task_id):
        lim = budget.card_limits(conn, task_id, board)
        if budget.over(budget.spend(conn, task_id), lim) is not None:
            pr = owner.open_core_pr(conn, task_id)

    def refused():
        if decision.pending(conn, task_id):
            return refuse("decision_pending")
        from hermes_cli.kanban_usage_ingress_schema import pending as ingress_pending
        if ingress_pending(conn, task_id):
            return refuse('usage_accounting_pending')
        from hermes_cli.kanban_usage_custody import shadow_pending
        import sqlite3
        from hermes_state_runtime import RuntimeStoreError
        try:
            if shadow_pending(conn, task_id):
                return refuse('usage_accounting_pending')
        except (sqlite3.Error, OSError, RuntimeStoreError, ValueError, TypeError):
            return refuse('usage_accounting_unavailable')
        from hermes_cli.kanban_usage_accounting import enforced
        if dispositions.present(conn, task_id):
            if home is None:
                return refuse('historical_intake_home_unavailable')
            from contextlib import nullcontext
            import sqlite3
            from hermes_cli import kanban_db as kb
            try:
                # Preflight may acquire a bounded writer snapshot; the actual
                # ready/review CAS reuses its existing writer and re-evaluates.
                with nullcontext() if conn.in_transaction else kb.write_txn(conn, no_retry=True):
                    state = dispositions.evaluate(conn, task_id, home)
                    if state.reason:
                        return refuse(state.reason)
                    if state.effective_pending:
                        return refuse('usage_accounting_pending')
            except (sqlite3.Error, Refused):
                return refuse('historical_accounting_unavailable')
        elif enforced(conn, task_id, accounting_cfg):
            return refuse('usage_accounting_pending')
        lim = budget.card_limits(conn, task_id, board)
        if budget.over(budget.spend(conn, task_id), lim) is None:
            return replan_refused(conn, task_id)
        if pr is None or pr not in owner.recognised_prs(conn, task_id):
            return refuse("spend_budget_exhausted")
        return replan_refused(conn, task_id)

    return refused
