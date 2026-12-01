"""Aurora primary-mode helpers for local gateway creation receipts (``hermes_state_local``)."""
from __future__ import annotations

import contextlib
import json
import threading
from datetime import datetime

from hermes_state_runtime import RuntimeStoreError, _json


def _commit_lock(db) -> threading.Lock:
    lock = db.__dict__.get("_aurora_local_commit_lock")
    if lock is None:
        with db._lock:
            lock = db.__dict__.get("_aurora_local_commit_lock")
            if lock is None:
                lock = threading.Lock()
                db.__dict__["_aurora_local_commit_lock"] = lock
    return lock


def _check_existing_receipt(db, sid: str, receipt: dict, request: dict):
    from hermes_state_local import POLICY_PREFIX, same_create_retry
    from hermes_state_policy_config import BLOB_PREFIX, _decode

    old = db.get_meta(POLICY_PREFIX + sid)
    if old is None:
        return None
    try:
        saved = _decode(old, lambda digest: db.get_meta(BLOB_PREFIX + digest))
        same = all(
            saved[k] == receipt[k]
            for k in ("profile_id", "principal_id", "request_id", "session_id", "route")
        )
        same = same and same_create_retry(
            saved["policy"], receipt["policy"]["request_json"], request
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeStoreError("storage_unavailable") from exc
    if not same:
        raise RuntimeStoreError("invalid_params")
    return saved


def _build_aurora_session_fields(receipt: dict) -> tuple[float, dict, dict, bool]:
    from gateway.session_policy import created_surface

    policy, entry = receipt["policy"], receipt["entry"]
    started = datetime.fromisoformat(entry["created_at"]).timestamp()
    creation = json.loads(policy["request_json"])
    meta = {
        "created_source": created_surface(policy["source"]),
        "user_id": receipt["principal_id"],
        "session_key": receipt["route"],
        "chat_id": entry["origin"]["chat_id"],
        "chat_type": "dm",
        "origin_json": _json(entry["origin"]),
    }
    if creation.get("agent_cli") is True:
        meta["model_config"] = {"_agent_cli": True}
    return started, policy, meta, bool(creation.get("hidden", False))


def commit_local_session_aurora(db, receipt: dict, request: dict, on_create):
    """Commit a local creation receipt when ``db._aurora_primary`` is enabled."""
    from hermes_cli.aurora_sessions import primary_delete_session, primary_upsert_session
    from hermes_state_local import POLICY_PREFIX, _row_cwd
    from hermes_state_mutation_retirement import RETIRED_PREFIX

    sid, route = receipt["session_id"], receipt["route"]
    with _commit_lock(db):
        if "legacy_session_id" in receipt:
            raise RuntimeStoreError("storage_unavailable")
        saved = _check_existing_receipt(db, sid, receipt, request)
        if saved is not None:
            return saved
        if db.get_meta(RETIRED_PREFIX + sid) is not None:
            raise RuntimeStoreError("not_found")
        if db.get_session(sid) is not None:
            raise RuntimeStoreError("storage_unavailable")
        if route in db.load_gateway_routing_entries(scope=""):
            raise RuntimeStoreError("admission_conflict")

        started, policy, meta, hidden = _build_aurora_session_fields(receipt)
        primary_upsert_session(
            sid,
            source=policy["source"],
            profile_name=db._aurora_profile_name(),
            model=policy["model"],
            cwd=_row_cwd(policy),
            started_at=started,
            last_activity_at=started,
            hidden=hidden,
            metadata=meta,
        )
        try:
            db.save_gateway_routing_entry(route, _json(receipt["entry"]), scope="")
            # Publish prefill before receipt becomes visible to concurrent local_receipt readers.
            if on_create is not None:
                on_create.publish()
            db.set_meta(POLICY_PREFIX + sid, _json(receipt))
        except BaseException:
            with contextlib.suppress(Exception):
                primary_delete_session(sid)
            raise
        return receipt


def local_receipt_aurora(db, session_id: str) -> dict:
    """Load a local creation receipt from ``db._aurora_meta`` in Aurora primary mode."""
    from hermes_state_local import POLICY_PREFIX
    from hermes_state_policy_config import BLOB_PREFIX, _decode

    raw = db.get_meta(POLICY_PREFIX + session_id)
    if raw is None:
        raise RuntimeStoreError("storage_unavailable")
    return _decode(raw, lambda digest: db.get_meta(BLOB_PREFIX + digest))


def end_idle_local_session_aurora(db, *, session_id: str, target_id: str, reason: str) -> int:
    """Stamp ``ended_at`` in Aurora only while the logical session has no active admissions."""
    from hermes_cli.aurora_sessions import AuroraRuntimeRefusal
    from hermes_state_runtime import list_session_admissions

    try:
        pending = list_session_admissions(db, session_id=session_id)
    except AuroraRuntimeRefusal as exc:
        if exc.reason == "not_found":
            return 0
        raise RuntimeStoreError(exc.reason) from exc
    if any(r.get("status") in ("queued", "started", "unknown") for r in pending):
        return 0
    row = db.get_session(target_id)
    if row is None or row.get("ended_at") is not None:
        return 0
    db.end_session(target_id, reason)
    return 1
