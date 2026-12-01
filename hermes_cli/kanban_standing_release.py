"""Standing release delegation: authenticated human-source grants, fleet spend bounds, and hard exclusions.

Policy (approved 2026-11-29, t_01a2256f1ef821c1 / t_01a22563f69ae3ef):
- Explicit standing delegation grant; agent ALWAYS stays ``actor_kind="agent"`` with a ``grant_id``
  (NEVER upgrades to ``writer_kind="human"``).
- Fixed 10 runs per release (``FIXED_RUNS_PER_RELEASE = 10``).
- Rolling 24h cap per card: max 3 delegated releases/card/24h, and the third recurring stop
  escalates to David BEFORE renewal (so stops 1 & 2 may auto-release; stop 3 escalates).
- Fleet delegated spend <= $20.00/UTC day with conservative pre-reservation; unknown pricing fails closed.
- Only an authenticated human source receipt (one-time consumed, tied to policy digest + action,
  bounded age, verified custody — never terminal masquerade) may create or revoke a grant.
- Hard exclusions always fail closed: ``provider_safety_refusal``, ``containment_hold``,
  ``safety_hold``, ``private_hold``, ``card_safety_exclusion``, ``needs_david_physically``,
  ``credential_grant``.

External Board boundary note:
  On synced primary boards, the Cloudflare Board worker (``worker/src/scope_renewal.ts``) must also
  accept delegated ``standing_release`` authority (deferred until Aurora cutover / Board worker deploy).
  This module owns the full Core grant ledger, authenticated source consumption, spend pre-reservation,
  exclusion checks, audit trail, and local-board atomic release execution.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from typing import Any, Callable, Mapping, Optional

FIXED_RUNS_PER_RELEASE = 10
MAX_RELEASES_PER_CARD_24H = 3
THIRD_STOP_ESCALATION_THRESHOLD = 2  # after 2 delegated releases in 24h, the 3rd recurring stop escalates first
DAILY_FLEET_BUDGET_USD = 20.0
ROLLING_WINDOW_SECONDS = 86_400
MAX_RECEIPT_AGE_S = 600
MAX_CLOCK_SKEW_S = 60

HARD_EXCLUSIONS = frozenset({
    "provider_safety_refusal",
    "containment_hold",
    "safety_hold",
    "private_hold",
    "card_safety_exclusion",
    "needs_david_physically",
    "credential_grant",
})

# Conservative upper-bound USD estimates per single agent run for known model families.
# Unknown models/providers MUST fail closed (never guess $0 or silently bypass the $20/UTC-day cap).
DEFAULT_CONSERVATIVE_RUN_COST_USD: dict[tuple[str, str], float] = {
    ("anthropic", "claude-sonnet-4-5"): 0.35,
    ("anthropic", "claude-opus-4-5"): 0.75,
    ("anthropic", "claude-opus-5-5"): 0.75,
    ("openai", "gpt-5"): 0.35,
    ("openai-codex", "gpt-5-codex"): 0.35,
    ("openai-codex", "gpt-6-astra"): 0.50,
    ("google", "gemini-2.5-pro"): 0.25,
    ("google", "gemini-3-pro"): 0.30,
    ("xai-oauth", "grok-4.7"): 0.30,
}

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS standing_release_grants (
        grant_id TEXT PRIMARY KEY,
        actor_gateway TEXT NOT NULL,
        actor_profile TEXT NOT NULL,
        actor_session TEXT NOT NULL,
        policy_digest TEXT NOT NULL,
        policy_json TEXT NOT NULL,
        source_operation_id TEXT NOT NULL UNIQUE,
        source_gateway TEXT NOT NULL,
        source_profile TEXT NOT NULL,
        source_session TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        revoked_at INTEGER,
        revoke_operation_id TEXT UNIQUE,
        revoke_reason TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS standing_release_source_receipts (
        operation_id TEXT PRIMARY KEY,
        action TEXT NOT NULL,
        policy_digest TEXT NOT NULL,
        consumed_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS standing_release_reservations (
        reservation_id TEXT PRIMARY KEY,
        grant_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        episode TEXT NOT NULL,
        utc_day TEXT NOT NULL,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        runs INTEGER NOT NULL,
        reserved_usd REAL NOT NULL,
        actual_usd REAL,
        status TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        UNIQUE(task_id, episode)
    )
    """,
)


class DelegationRefused(ValueError):
    """Structured fail-closed refusal for standing release delegation."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class StandingPolicy:
    version: int = 1
    runs_per_release: int = FIXED_RUNS_PER_RELEASE
    max_releases_per_card_24h: int = MAX_RELEASES_PER_CARD_24H
    escalate_after_releases_24h: int = THIRD_STOP_ESCALATION_THRESHOLD
    daily_fleet_budget_usd: float = DAILY_FLEET_BUDGET_USD
    hard_exclusions: tuple[str, ...] = tuple(sorted(HARD_EXCLUSIONS))

    def __post_init__(self) -> None:
        if self.version != 1:
            raise DelegationRefused("invalid_policy", "unsupported standing policy version")
        if self.runs_per_release != FIXED_RUNS_PER_RELEASE:
            raise DelegationRefused("invalid_policy", f"runs_per_release must be fixed at {FIXED_RUNS_PER_RELEASE}")
        if not 1 <= self.max_releases_per_card_24h <= MAX_RELEASES_PER_CARD_24H:
            raise DelegationRefused("invalid_policy", f"max_releases_per_card_24h must be 1..{MAX_RELEASES_PER_CARD_24H}")
        if not 0 < self.daily_fleet_budget_usd <= DAILY_FLEET_BUDGET_USD:
            raise DelegationRefused("invalid_policy", f"daily_fleet_budget_usd must be in (0, {DAILY_FLEET_BUDGET_USD}]")
        if not HARD_EXCLUSIONS.issubset(set(self.hard_exclusions)):
            raise DelegationRefused("invalid_policy", "policy may not drop any hard exclusion")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "runs_per_release": self.runs_per_release,
            "max_releases_per_card_24h": self.max_releases_per_card_24h,
            "escalate_after_releases_24h": self.escalate_after_releases_24h,
            "daily_fleet_budget_usd": round(float(self.daily_fleet_budget_usd), 4),
            "hard_exclusions": list(sorted(set(self.hard_exclusions))),
        }


def policy_digest(policy: StandingPolicy) -> str:
    canonical = json.dumps(policy.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def utc_day_key(now: Optional[float] = None) -> str:
    ts = time.time() if now is None else float(now)
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def ensure_schema(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)


def sign_human_source_receipt(receipt: Mapping[str, Any], *, secret: bytes) -> str:
    """Deterministic HMAC-SHA256 over canonical authenticated human-source fields."""
    fields = {
        "action": receipt["action"],
        "operation_id": receipt["operation_id"],
        "policy_digest": receipt["policy_digest"],
        "recorded_at": int(receipt["recorded_at"]),
        "source_gateway": receipt["source_gateway"],
        "source_profile": receipt["source_profile"],
        "source_session": receipt["source_session"],
        "target_grant_id": receipt.get("target_grant_id") or "",
    }
    msg = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def verify_human_source_receipt(
    receipt: Any,
    *,
    expected_action: str,
    expected_policy_digest: str,
    expected_grant_id: str = "",
    now: Optional[float] = None,
    secret: Optional[bytes] = None,
    verifier: Optional[Callable[[Mapping[str, Any]], bool]] = None,
) -> dict[str, Any]:
    """Authenticate a recorded human-source receipt; rejects forged, stale, mutated, or non-human callers."""
    if not isinstance(receipt, Mapping):
        raise DelegationRefused("forged_source", "authenticated human source receipt is required")
    if receipt.get("actor_kind") not in (None, "human"):
        raise DelegationRefused("not_human_source", "terminal/agent caller may not mint human-source grant authority")
    if receipt.get("recorded") is not True:
        raise DelegationRefused("forged_source", "source operation is not recorded")
    op_id = str(receipt.get("operation_id") or "").strip()
    src_gw = str(receipt.get("source_gateway") or "").strip()
    src_prof = str(receipt.get("source_profile") or "").strip()
    src_sess = str(receipt.get("source_session") or "").strip()
    action = str(receipt.get("action") or "").strip()
    digest = str(receipt.get("policy_digest") or "").strip()
    target_gid = str(receipt.get("target_grant_id") or "").strip()
    recorded_at = receipt.get("recorded_at")
    if not all((op_id, src_gw, src_prof, src_sess)) or isinstance(recorded_at, bool) or not isinstance(recorded_at, (int, float)):
        raise DelegationRefused("forged_source", "incomplete authenticated human source receipt")
    if action != expected_action:
        raise DelegationRefused("mutated_source", f"source receipt action {action!r} does not match {expected_action!r}")
    if not hmac.compare_digest(digest, expected_policy_digest):
        raise DelegationRefused("mutated_source", "source receipt policy_digest does not match grant policy")
    if expected_grant_id and target_gid != expected_grant_id:
        raise DelegationRefused("mutated_source", "source receipt target_grant_id mismatch")
    ts = time.time() if now is None else float(now)
    age = ts - float(recorded_at)
    if age > MAX_RECEIPT_AGE_S or age < -MAX_CLOCK_SKEW_S:
        raise DelegationRefused("stale_source", f"human source receipt age {age:.1f}s is outside allowed freshness window")
    if verifier is not None:
        if not verifier(receipt):
            raise DelegationRefused("forged_source", "human source verifier rejected receipt")
    elif secret is not None:
        supplied = str(receipt.get("proof_hmac") or "")
        expected = sign_human_source_receipt(receipt, secret=secret)
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise DelegationRefused("forged_source", "invalid human source receipt HMAC signature")
    else:
        raise DelegationRefused("forged_source", "no human source verifier or custody secret configured")
    return {
        "operation_id": op_id,
        "source_gateway": src_gw,
        "source_profile": src_prof,
        "source_session": src_sess,
        "action": action,
        "policy_digest": digest,
        "recorded_at": int(recorded_at),
    }


def _consume_receipt_in_txn(conn: sqlite3.Connection, verified: dict[str, Any], now_int: int) -> None:
    try:
        conn.execute(
            "INSERT INTO standing_release_source_receipts (operation_id, action, policy_digest, consumed_at) "
            "VALUES (?, ?, ?, ?)",
            (verified["operation_id"], verified["action"], verified["policy_digest"], now_int),
        )
    except sqlite3.IntegrityError as exc:
        raise DelegationRefused("replayed_source", f"human source receipt {verified['operation_id']!r} was already consumed") from exc


def create_grant(
    conn: sqlite3.Connection,
    *,
    actor_gateway: str,
    actor_profile: str,
    actor_session: str,
    human_receipt: Mapping[str, Any],
    policy: Optional[StandingPolicy] = None,
    ttl_seconds: int = 7 * 86_400,
    now: Optional[float] = None,
    secret: Optional[bytes] = None,
    verifier: Optional[Callable[[Mapping[str, Any]], bool]] = None,
) -> dict[str, Any]:
    """Create a one-time-authenticated standing delegation grant bound to policy_digest."""
    from hermes_cli import kanban_db as kb

    pol = policy or StandingPolicy()
    digest = policy_digest(pol)
    ts = time.time() if now is None else float(now)
    now_int = int(ts)
    if not 60 <= int(ttl_seconds) <= 30 * 86_400:
        raise DelegationRefused("invalid_ttl", "standing grant ttl_seconds must be between 60s and 30 days")
    if not all((actor_gateway.strip(), actor_profile.strip(), actor_session.strip())):
        raise DelegationRefused("invalid_actor", "actor gateway, profile, and session are required")
    verified = verify_human_source_receipt(
        human_receipt,
        expected_action="create_grant",
        expected_policy_digest=digest,
        now=ts,
        secret=secret,
        verifier=verifier,
    )
    grant_id = f"srg_{uuid.uuid4().hex[:16]}"
    with kb.write_txn(conn):
        ensure_schema(conn)
        _consume_receipt_in_txn(conn, verified, now_int)
        conn.execute(
            "INSERT INTO standing_release_grants ("
            "grant_id, actor_gateway, actor_profile, actor_session, policy_digest, policy_json, "
            "source_operation_id, source_gateway, source_profile, source_session, created_at, expires_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                grant_id, actor_gateway.strip(), actor_profile.strip(), actor_session.strip(),
                digest, json.dumps(pol.to_dict(), sort_keys=True),
                verified["operation_id"], verified["source_gateway"], verified["source_profile"],
                verified["source_session"], now_int, now_int + int(ttl_seconds),
            ),
        )
    return {
        "grant_id": grant_id,
        "actor_kind": "agent",
        "actor_gateway": actor_gateway.strip(),
        "actor_profile": actor_profile.strip(),
        "actor_session": actor_session.strip(),
        "policy_digest": digest,
        "policy": pol.to_dict(),
        "created_at": now_int,
        "expires_at": now_int + int(ttl_seconds),
        "revoked_at": None,
    }


def revoke_grant(
    conn: sqlite3.Connection,
    *,
    grant_id: str,
    human_receipt: Mapping[str, Any],
    reason: str = "revoked by human",
    now: Optional[float] = None,
    secret: Optional[bytes] = None,
    verifier: Optional[Callable[[Mapping[str, Any]], bool]] = None,
) -> dict[str, Any]:
    """Revoke a standing delegation grant atomically and cancel its unfinalized reservations."""
    from hermes_cli import kanban_db as kb

    ts = time.time() if now is None else float(now)
    now_int = int(ts)
    with kb.write_txn(conn):
        ensure_schema(conn)
        row = conn.execute("SELECT * FROM standing_release_grants WHERE grant_id = ?", (grant_id,)).fetchone()
        if row is None:
            raise DelegationRefused("unknown_grant", f"standing grant {grant_id!r} not found")
        if row["revoked_at"] is not None:
            raise DelegationRefused("already_revoked", f"standing grant {grant_id!r} is already revoked")
        verified = verify_human_source_receipt(
            human_receipt,
            expected_action="revoke_grant",
            expected_policy_digest=row["policy_digest"],
            expected_grant_id=grant_id,
            now=ts,
            secret=secret,
            verifier=verifier,
        )
        _consume_receipt_in_txn(conn, verified, now_int)
        conn.execute(
            "UPDATE standing_release_grants SET revoked_at=?, revoke_operation_id=?, revoke_reason=? "
            "WHERE grant_id=? AND revoked_at IS NULL",
            (now_int, verified["operation_id"], str(reason or "revoked by human")[:500], grant_id),
        )
        # Fence revocation races: cancel any still-pending unfinalized reservations under this grant.
        cancelled = conn.execute(
            "UPDATE standing_release_reservations SET status='cancelled', updated_at=? "
            "WHERE grant_id=? AND status='reserved'",
            (now_int, grant_id),
        ).rowcount
    return {"grant_id": grant_id, "revoked_at": now_int, "cancelled_reservations": int(cancelled)}


def estimate_release_cost_usd(
    provider: str,
    model: str,
    *,
    runs: int = FIXED_RUNS_PER_RELEASE,
    pricing: Optional[Mapping[tuple[str, str], float]] = None,
) -> float:
    """Conservative upper-bound USD estimate for ``runs`` runs. Fails closed on unknown pricing."""
    table = DEFAULT_CONSERVATIVE_RUN_COST_USD if pricing is None else pricing
    key = ((provider or "").strip().lower(), (model or "").strip().lower())
    per_run = table.get(key)
    if per_run is None or isinstance(per_run, bool) or not isinstance(per_run, (int, float)) or per_run <= 0:
        raise DelegationRefused("unknown_pricing", f"no trusted conservative pricing for ({key[0]!r}, {key[1]!r}); failing closed")
    return round(float(per_run) * int(runs), 4)


def _check_hard_exclusions(conn: sqlite3.Connection, task_id: str, stop_flags: Mapping[str, Any]) -> None:
    """Fail closed on ANY hard exclusion (safety refusal, containment, private/safety hold, physical David, credentials)."""
    for flag in sorted(HARD_EXCLUSIONS):
        if stop_flags.get(flag) is True or stop_flags.get("exclusion") == flag or stop_flags.get("cause") == flag:
            raise DelegationRefused(flag, f"hard exclusion {flag!r} prohibits standing delegated release")
    cause = str(stop_flags.get("cause") or "").strip().lower()
    if cause == "safety_refusal":
        raise DelegationRefused("provider_safety_refusal", "provider safety refusal is hard-excluded from standing delegation")
    # Live DB checks when task exists on this board.
    from hermes_cli.kanban_refusal_receipt import restricted as safety_restricted
    if safety_restricted(conn, task_id):
        raise DelegationRefused("provider_safety_refusal", "card carries a safety refusal restriction")
    from hermes_cli.kanban_containment_guard import pending as containment_pending
    if containment_pending(conn, task_id):
        raise DelegationRefused("containment_hold", "card carries a containment hold")
    row = conn.execute("SELECT block_kind, human_request FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is not None:
        if row["block_kind"] in ("needs_input", "needs_approval", "needs_credentials", "needs_human"):
            raise DelegationRefused("needs_david_physically", f"block_kind={row['block_kind']!r} requires David")
        if row["human_request"]:
            try:
                hr = json.loads(row["human_request"]) if isinstance(row["human_request"], str) else row["human_request"]
            except ValueError:
                hr = {"raw": True}
            if isinstance(hr, dict) and hr.get("interaction") in ("credentials", "physical", "safety"):
                raise DelegationRefused("credential_grant" if hr.get("interaction") == "credentials" else "needs_david_physically",
                                        "human_request requires David directly")


def fleet_spend_for_day(conn: sqlite3.Connection, utc_day: str) -> float:
    """Conservative fleet delegated spend for ``utc_day``: reserved + max(reserved, actual) for settled/uncertain rows."""
    ensure_schema(conn)
    row = conn.execute(
        "SELECT COALESCE(SUM(CASE "
        "WHEN status = 'reserved' THEN reserved_usd "
        "WHEN status = 'settled' THEN COALESCE(actual_usd, reserved_usd) "
        "ELSE 0.0 END), 0.0) FROM standing_release_reservations WHERE utc_day = ?",
        (utc_day,),
    ).fetchone()
    return round(float(row[0] or 0.0), 4)


def delegated_release_count_24h(conn: sqlite3.Connection, task_id: str, *, now: Optional[float] = None) -> int:
    ensure_schema(conn)
    ts = int(time.time() if now is None else now)
    row = conn.execute(
        "SELECT COUNT(*) FROM standing_release_reservations "
        "WHERE task_id = ? AND status IN ('reserved', 'settled') AND created_at > ?",
        (task_id, ts - ROLLING_WINDOW_SECONDS),
    ).fetchone()
    return int(row[0] or 0)


def active_grant_for_actor(
    conn: sqlite3.Connection,
    *,
    actor_gateway: str,
    actor_profile: str,
    actor_session: str,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Return the newest live standing grant covering this agent actor, or None."""
    ensure_schema(conn)
    ts = int(time.time() if now is None else now)
    row = conn.execute(
        "SELECT * FROM standing_release_grants "
        "WHERE actor_gateway = ? AND actor_profile = ? AND actor_session IN (?, '*') "
        "AND revoked_at IS NULL AND expires_at > ? "
        "ORDER BY (actor_session = '*') ASC, created_at DESC LIMIT 1",
        (actor_gateway, actor_profile, actor_session, ts),
    ).fetchone()
    return dict(row) if row is not None else None


def evaluate_and_release(
    conn: sqlite3.Connection,
    *,
    grant_id: str,
    actor_gateway: str,
    actor_profile: str,
    actor_session: str,
    task_id: str,
    episode: str,
    provider: str,
    model: str,
    stop_flags: Optional[Mapping[str, Any]] = None,
    pricing: Optional[Mapping[tuple[str, str], float]] = None,
    now: Optional[float] = None,
    apply_local_transition: bool = True,
) -> dict[str, Any]:
    """Atomically verify grant, exclusions, 24h cap/third-stop escalation, and $20/UTC-day fleet budget,
    pre-reserve cost, audit with grant_id + episode + actor_kind='agent', and release an eligible stop."""
    from hermes_cli import kanban_db as kb

    ts = time.time() if now is None else float(now)
    now_int = int(ts)
    day = utc_day_key(ts)
    flags = dict(stop_flags or {})
    est_usd = estimate_release_cost_usd(provider, model, runs=FIXED_RUNS_PER_RELEASE, pricing=pricing)

    escalated = None
    with kb.write_txn(conn):
        ensure_schema(conn)
        grant = conn.execute("SELECT * FROM standing_release_grants WHERE grant_id = ?", (grant_id,)).fetchone()
        if grant is None:
            raise DelegationRefused("unknown_grant", f"standing grant {grant_id!r} not found")
        if grant["revoked_at"] is not None:
            raise DelegationRefused("grant_revoked", f"standing grant {grant_id!r} has been revoked")
        if int(grant["expires_at"]) <= now_int:
            raise DelegationRefused("grant_expired", f"standing grant {grant_id!r} has expired")
        if (grant["actor_gateway"] != actor_gateway
                or grant["actor_profile"] != actor_profile
                or grant["actor_session"] not in (actor_session, "*")):
            raise DelegationRefused("actor_mismatch", "caller does not match the standing grant's actor scope")

        pol_dict = json.loads(grant["policy_json"])
        pol = StandingPolicy(
            version=pol_dict["version"],
            runs_per_release=pol_dict["runs_per_release"],
            max_releases_per_card_24h=pol_dict["max_releases_per_card_24h"],
            escalate_after_releases_24h=pol_dict["escalate_after_releases_24h"],
            daily_fleet_budget_usd=pol_dict["daily_fleet_budget_usd"],
            hard_exclusions=tuple(pol_dict["hard_exclusions"]),
        )
        if not hmac.compare_digest(policy_digest(pol), grant["policy_digest"]):
            raise DelegationRefused("policy_digest_mismatch", "stored standing policy failed digest verification")

        _check_hard_exclusions(conn, task_id, flags)

        # Idempotency per (task_id, episode).
        dup = conn.execute(
            "SELECT reservation_id FROM standing_release_reservations WHERE task_id = ? AND episode = ?",
            (task_id, episode),
        ).fetchone()
        if dup is not None:
            raise DelegationRefused("episode_already_released", f"stop episode {episode!r} already processed")

        # Rolling 24h cap + third recurring stop escalates to David before renewal.
        prior_24h = delegated_release_count_24h(conn, task_id, now=ts)
        if prior_24h >= pol.escalate_after_releases_24h or prior_24h >= pol.max_releases_per_card_24h:
            if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                kb._append_event(conn, task_id, "standing_release_escalated", {
                    "grant_id": grant_id, "episode": episode, "actor_kind": "agent",
                    "releases_in_24h": prior_24h, "reason": "third_stop_escalation_required",
                })
            escalate_msg = (
                f"card {task_id} already had {prior_24h} delegated releases in rolling 24h; "
                "third recurring stop escalates to David before renewal"
            )
            escalated = escalate_msg
        if escalated is None:
            # Atomic $20/UTC-day fleet spend pre-reservation.
            day_spent = fleet_spend_for_day(conn, day)
            if round(day_spent + est_usd, 4) > pol.daily_fleet_budget_usd:
                raise DelegationRefused(
                    "fleet_budget_exceeded",
                    f"fleet delegated spend for {day} (${day_spent:.2f} + ${est_usd:.2f}) exceeds "
                    f"${pol.daily_fleet_budget_usd:.2f}/UTC-day cap",
                )

            res_id = f"srr_{uuid.uuid4().hex[:16]}"
            conn.execute(
                "INSERT INTO standing_release_reservations ("
                "reservation_id, grant_id, task_id, episode, utc_day, provider, model, runs, "
                "reserved_usd, actual_usd, status, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'reserved', ?, ?)",
                (res_id, grant_id, task_id, episode, day, provider.strip().lower(), model.strip().lower(),
                 pol.runs_per_release, est_usd, now_int, now_int),
            )

            new_status = None
            task = kb.get_task(conn, task_id)
            if task is not None:
                audit_payload = {
                    "version": 1,
                    "grant_id": grant_id,
                    "reservation_id": res_id,
                    "episode": episode,
                    "actor_kind": "agent",  # NEVER writer_kind="human"
                    "actor_gateway": actor_gateway,
                    "actor_profile": actor_profile,
                    "actor_session": actor_session,
                    "authority_kind": "standing_release_delegation",
                    "runs": pol.runs_per_release,
                    "reserved_usd": est_usd,
                    "utc_day": day,
                    "policy_digest": grant["policy_digest"],
                }
                kb._append_event(conn, task_id, "standing_release_applied", audit_payload)
                if apply_local_transition and task.status == "triage":
                    open_parents = [pid for pid, st in kb.parent_states(conn, task_id) if st not in ("done", "archived")]
                    new_status = "todo" if open_parents else "ready"
                    conn.execute("UPDATE tasks SET status = ? WHERE id = ? AND status = 'triage'", (new_status, task_id))
                    kb.add_comment(
                        conn, task_id, "kanban-standing-release",
                        f"Standing delegated release applied under grant {grant_id} (actor_kind=agent, "
                        f"episode={episode}, runs={pol.runs_per_release}, reserved=${est_usd:.2f} UTC {day}).",
                        system=True,
                    )

    if escalated is not None:
        raise DelegationRefused("third_stop_escalation_required", escalated)

    return {
        "ok": True,
        "grant_id": grant_id,
        "reservation_id": res_id,
        "task_id": task_id,
        "episode": episode,
        "actor_kind": "agent",
        "runs": pol.runs_per_release,
        "reserved_usd": est_usd,
        "utc_day": day,
        "new_status": new_status,
        "policy_digest": grant["policy_digest"],
    }


def settle_reservation(conn: sqlite3.Connection, reservation_id: str, *, actual_usd: Optional[float],
                       now: Optional[float] = None) -> dict[str, Any]:
    """Settle a reservation after runs finish. If actual_usd is None (uncertain), retains reserved_usd liability."""
    from hermes_cli import kanban_db as kb

    now_int = int(time.time() if now is None else now)
    if actual_usd is not None and (isinstance(actual_usd, bool) or not isinstance(actual_usd, (int, float)) or actual_usd < 0):
        raise DelegationRefused("invalid_actual_cost", "actual_usd must be a non-negative number or None")
    with kb.write_txn(conn):
        ensure_schema(conn)
        row = conn.execute("SELECT * FROM standing_release_reservations WHERE reservation_id = ?", (reservation_id,)).fetchone()
        if row is None:
            raise DelegationRefused("unknown_reservation", f"reservation {reservation_id!r} not found")
        final_usd = float(row["reserved_usd"]) if actual_usd is None else round(float(actual_usd), 4)
        conn.execute(
            "UPDATE standing_release_reservations SET status='settled', actual_usd=?, updated_at=? "
            "WHERE reservation_id=?",
            (final_usd, now_int, reservation_id),
        )
    return {"reservation_id": reservation_id, "status": "settled", "settled_usd": final_usd}


def can_delegate_instead_of_human_ask(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    actor_gateway: str,
    actor_profile: str,
    actor_session: str,
    provider: str,
    model: str,
    stop_flags: Optional[Mapping[str, Any]] = None,
    pricing: Optional[Mapping[tuple[str, str], float]] = None,
    now: Optional[float] = None,
) -> Optional[str]:
    """Producer helper: returns live grant_id if an eligible stop can be released under standing
    delegation without filing a human-only ask; returns None when David must be asked."""
    ts = time.time() if now is None else float(now)
    grant = active_grant_for_actor(
        conn, actor_gateway=actor_gateway, actor_profile=actor_profile, actor_session=actor_session, now=ts
    )
    if grant is None:
        return None
    try:
        est = estimate_release_cost_usd(provider, model, runs=FIXED_RUNS_PER_RELEASE, pricing=pricing)
        _check_hard_exclusions(conn, task_id, dict(stop_flags or {}))
        pol = json.loads(grant["policy_json"])
        if delegated_release_count_24h(conn, task_id, now=ts) >= pol["escalate_after_releases_24h"]:
            return None
        if round(fleet_spend_for_day(conn, utc_day_key(ts)) + est, 4) > float(pol["daily_fleet_budget_usd"]):
            return None
    except DelegationRefused:
        return None
    return str(grant["grant_id"])
