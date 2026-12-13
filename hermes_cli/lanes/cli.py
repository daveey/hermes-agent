"""Lane-policy CLI rendering; switch validation stays in CP."""
from __future__ import annotations

import json
import os
import sys

from hermes_cli.control_plane import ControlPlaneError
from hermes_cli.lanes import policy


def _set(args, cp):
    changes = json.loads(args.changes)
    return policy.set_policy(cp, lane=args.lane, changes=changes, reason=args.reason,
                             session_id=os.environ.get("HERMES_SESSION_ID", "cli"),
                             ttl_seconds=args.ttl_seconds, dry_run=args.dry_run,
                             expected_revision=args.expected_revision)


def _trigger(args, cp):
    return policy.trigger(cp, lane=args.lane, role=args.role,
                          session_id=os.environ.get("HERMES_SESSION_ID", "cli"),
                          idempotency_key=args.idempotency_key)


_ACTIONS = {
    "describe": lambda args, cp: policy.describe(cp),
    "policy": lambda args, cp: policy.view(cp, args.lane),
    "set": _set,
    "trigger": _trigger,
    "history": lambda args, cp: policy.history(cp, lane=args.lane, limit=args.limit),
}


def dispatch(args, cp, as_json: bool) -> int | None:
    handler = _ACTIONS.get(getattr(args, "lanes_action", ""))
    if handler is None:
        return None
    try:
        result = handler(args, cp)
    except ControlPlaneError as exc:
        # Unlike str(exc), detail preserves the complete 403/409/422 body.
        if as_json:
            print(json.dumps({"error": str(exc), "status": exc.status, "detail": exc.detail}))
        else:
            print(json.dumps(exc.detail, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0
