"""Lane worker ceilings with work-conserving fallback when all other lanes are idle.

Use the existing fleet/local running census. The final check is inside the local
claim transaction, so serial claims cannot spend one local slot twice. Replica
observations are not a distributed reservation across gateways.

Work-conserving rule (opt-in ``kanban.admission.work_conserving: true``; default ``false`` keeps hard ceilings):
- ``max_workers == 0`` is an explicit hard zero-worker stop and ALWAYS blocks.
- ``max_workers > 0`` caps concurrency whenever at least one other non-paused,
  non-capped lane has claimable ``ready`` or ``review`` work.
- When EVERY other non-paused lane has 0 claimable ``ready``/``review`` cards,
  positive ``max_workers`` yields so ready cards are not artificially starved
  while free worker slots sit idle. Explicit ``paused: true`` and daily caps
  (``cards_per_day`` / ``usd_per_day``) remain enforced separately.
"""
from hermes_cli import kanban_lanes as lanes


def _policy():
    pol = lanes.safe_policy()
    if pol is None or pol.shadow or not any(s.max_workers is not None for s in pol.lanes.values()):
        return None
    return pol


def _other_claimable_lane_exists(conn, pol, excluded_lane: str, counts: dict[str, int]) -> bool:
    """True when any other non-paused lane below its own cap has unclaimed ready/review work."""
    from hermes_cli.kanban_containment_connections import held as containment_held
    from hermes_cli.kanban_home_transfer import frozen

    rows = conn.execute(
        "SELECT id, tenant FROM tasks WHERE status IN ('ready', 'review') AND claim_lock IS NULL"
    ).fetchall()
    for row in rows:
        tid = row["id"]
        other = pol.lane_of(row["tenant"])
        if other == excluded_lane:
            continue
        spec = pol.lanes[other]
        if spec.paused:
            continue
        if spec.max_workers is not None and (spec.max_workers == 0 or counts.get(other, 0) >= spec.max_workers):
            continue
        if frozen(conn, tid) or containment_held(conn, tid):
            continue
        return True
    return False


def at_capacity(conn, task_id):
    """Recheck immediately before ready/review CAS; an echoed own claim counts only once."""
    pol = _policy()
    if pol is None:
        return False
    row = conn.execute("SELECT tenant, status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        return False
    name = pol.lane_of(row["tenant"])
    cap = pol.lanes[name].max_workers
    if cap is None:
        return False
    counts = lanes._running(conn, pol)
    count = counts[name] - int(row["status"] == "running")
    if count >= cap:
        if cap > 0 and pol.work_conserving and not _other_claimable_lane_exists(conn, pol, name, counts):
            return False
        from hermes_cli.kanban_lane_samples import rejected_at_claim
        rejected_at_claim(name, task_id, count)
        return True
    return False


def drop_full(conn, rows):
    """Filter full lanes without consuming slots for candidates not actually claimed.

    Under ``work_conserving=True`` (opt-in), a lane with ``max_workers > 0`` is only
    filtered when at least one other non-paused, non-full lane has claimable work.
    Explicit ``max_workers == 0`` always filters.
    """
    pol = _policy()
    if pol is None or not rows:
        return rows
    counts = lanes._running(conn, pol)
    names, _alarms = lanes._candidate_lanes(conn, pol, [row["id"] for row in rows])
    full = set()
    for name, spec in pol.lanes.items():
        if spec.max_workers is None or counts[name] < spec.max_workers:
            continue
        if (
            spec.max_workers == 0
            or not pol.work_conserving
            or _other_claimable_lane_exists(conn, pol, name, counts)
        ):
            full.add(name)
    from hermes_cli.kanban_lane_samples import rejected
    for name in full:
        rejected([row["id"] for row in rows if names.get(row["id"], pol.default) == name],
                 names, pol.default, counts[name])
    return [row for row in rows if names.get(row["id"], pol.default) not in full]
