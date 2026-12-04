"""Worker-advertised exact child lifecycle IPC (no legacy fallback on ambiguity).

This scoped bridge is lifecycle-only. It does not fence all ingress or authorize
artifact deletion, source retirement, workspace reuse or a machine-zero sample.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import uuid
from typing import Any, Mapping

_KEYS = ("HERMES_CHILD_SETTLEMENT_PROTOCOL", "HERMES_CHILD_SETTLEMENT_SOCKET",
         "HERMES_CHILD_SETTLEMENT_TOKEN", "HERMES_CHILD_SETTLEMENT_WORKER_ID")
_MAX_FRAME = 1024 * 1024


def bridge_advertised(env: Mapping[str, str]) -> bool:
    """Partial advertisement is still a mandate to refuse, not legacy fallback."""
    return any(key in env for key in _KEYS)


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def child_settlement(destination: str, run_id: str, operation: str, payload: dict[str, Any], *,
                     env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """Return None only when no bridge was advertised; every other fault refuses.

    The daemon owns/fsyncs the private intent and independently reads back the CP
    receipt before replying. This client never sends the mutation directly when
    a bridge is advertised, even on 404/409/timeout/partial configuration.
    """
    src = os.environ if env is None else env
    if not bridge_advertised(src):
        return None
    if (src.get(_KEYS[0]) != "1" or not all(src.get(key) for key in _KEYS)
            or operation not in ("complete", "block", "wait", "continue_wait")
            or run_id != src.get("HERMES_CONTROL_PLANE_RUN_ID")
            or not src.get("HERMES_CONTROL_PLANE_CARD_ID")):
        raise RuntimeError("child settlement bridge identity unavailable")
    if str(uuid.UUID(run_id)) != run_id:
        raise ValueError("invalid child settlement run identity")
    if operation in ("wait", "continue_wait") and payload.get("expected_run_id") != run_id:
        raise RuntimeError("child wait settlement fence unavailable")
    worker = src[_KEYS[3]]
    identity = {"protocol_version": 1, "run_id": run_id, "worker_id": worker,
                "operation": operation, "payload": payload}
    digest = hashlib.sha256(_canonical(identity)).hexdigest()
    value = {"version": 1, "token": src[_KEYS[2]], "destination": destination,
             "run_id": run_id, "operation": operation, "payload": payload}
    frame = _canonical(value) + b"\n"
    if len(frame) > _MAX_FRAME:
        raise ValueError("child settlement frame too large")
    address = src[_KEYS[1]]
    if address.startswith("@"):
        address = "\0" + address[1:]
    # Do not reflect local endpoint, lease, request, or transport exception text.
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(180)
            sock.connect(address)
            sock.sendall(frame)
            with sock.makefile("rb") as stream:
                raw = stream.readline(_MAX_FRAME + 1)
        if len(raw) > _MAX_FRAME or not raw.endswith(b"\n"):
            raise ValueError("invalid child settlement response")
        reply = json.loads(raw)
    except (OSError, ValueError):
        raise RuntimeError("child settlement bridge unresolved") from None
    receipt = reply.get("receipt") if isinstance(reply, dict) else None
    if not isinstance(receipt, dict) or reply.get("ok") is not True:
        raise RuntimeError("child settlement bridge unresolved")
    try:
        valid = (type(receipt.get("protocol_version")) is int and receipt["protocol_version"] == 1
                 and receipt.get("scope") == "lifecycle-only" and receipt.get("run_id") == run_id
                 and receipt.get("card_id") == src["HERMES_CONTROL_PLANE_CARD_ID"]
                 and receipt.get("worker_id") == worker and receipt.get("operation") == operation
                 and receipt.get("request_sha256") == digest
                 and str(uuid.UUID(receipt["receipt_id"])) == receipt["receipt_id"]
                 and type(receipt.get("accepted_at_ms")) is int and receipt["accepted_at_ms"] > 0
                 and (operation not in ("wait", "continue_wait") or (
                     receipt.get("run_status") == "released"
                     and isinstance(receipt.get("wait_id"), str)
                     and str(uuid.UUID(receipt["wait_id"])) == receipt["wait_id"]))
                 and receipt.get("run_status") in ("running", "done", "failed", "released", "blocked", "interrupted", "timed_out", "cancelled"))
    except (ValueError, TypeError, KeyError, AttributeError):
        valid = False
    if not valid:
        raise RuntimeError("child settlement receipt mismatch")
    return reply
