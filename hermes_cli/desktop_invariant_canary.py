"""Live pre-rollover Desktop invariant canary for always-on dashboard backends.

Fast (<1 s warm, bounded cold session-panel warmup), read-only, self-contained
(stdlib-only so the system-python3 always-on roller can import it directly
without the venv). Validates key user-visible invariants against a candidate
backend (:9148-:9151) BEFORE the :9147 proxy switches traffic to it:

a. API reachability & non-empty sessions: GET /api/sessions?limit=100 returns
   HTTP 200 with a valid, non-empty JSON session list.
b. Aurora Zero-SQLite FD check (when pid is given and HERMES_AURORA_PRIMARY=1):
   inspects /proc/<pid>/fd on Linux and fails if any open FD targets legacy
   state.db, shared-state.db, kanban.db, kanban/boards/*/kanban.db,
   kanban/sync-shadow/*.db, or kanban/origin-ledger.db (or their -wal/-shm/
   -journal sidecars), while ignoring benign local DBs such as
   cron/executions.db and async-delegations.db.
c. No empty red sessions: for sampled sessions with
   outcome.status.presentation.stripe == "stuck" and kanban_blocked > 0,
   POST /api/plugins/session-panel/changes must return a panel model with
   needs_you or stuck rows > 0.
d. Timers & runtime estimates present when open cards exist:
   - sessions with kanban_running > 0 or kanban_blocked > 0 must carry
     non-empty kanban_timed_cards with valid positive finite ``since``.
   - sessions with kanban_external_cards must have valid eta (when present:
     wait_kind in ('ci', 'deploy', 'clock') and positive finite waited_since),
     and delivery-wait-only sessions (no kanban_blocked, no kanban_running,
     not muted/external-down/decision/running) must have stripe == 'external'.
e. Lanes & fleet sanity: GET /api/plugins/lanes/v1/lanes returns HTTP 200 with
   source == 'aurora' when Aurora is enabled. Emits a non-fatal warning if
   online worker capacity > 0 and unblocked ready cards > 0 while running == 0.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import http.client
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

DEFAULT_HOST = "127.0.0.1"
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_PANEL_POLL_INTERVAL_S = 0.25
DEFAULT_MAX_STUCK_SAMPLE = 10
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

VALID_WAIT_KINDS = frozenset({"ci", "deploy", "clock"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SIDECAR_RE = re.compile(r"-(?:wal|shm|journal)$")
_FORBIDDEN_SYNC_SHADOW_RE = re.compile(r"(?:^|/)kanban/sync-shadow/[^/]+\.db$")
_FORBIDDEN_BOARD_DB_RE = re.compile(r"(?:^|/)kanban/boards/[^/]+/kanban\.db$")
_FORBIDDEN_ORIGIN_LEDGER_RE = re.compile(r"(?:^|/)kanban/origin-ledger\.db$")
_FORBIDDEN_BASENAMES = frozenset({"state.db", "shared-state.db", "kanban.db", "origin-ledger.db"})


def _is_truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _is_positive_finite(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0


def _session_status(session: Mapping[str, Any]) -> dict[str, Any]:
    outcome = session.get("outcome")
    if not isinstance(outcome, Mapping):
        return {}
    status = outcome.get("status")
    return dict(status) if isinstance(status, Mapping) else {}


def _session_stripe(session: Mapping[str, Any]) -> Optional[str]:
    status = _session_status(session)
    pres = status.get("presentation")
    if not isinstance(pres, Mapping):
        return None
    stripe = pres.get("stripe")
    return stripe if isinstance(stripe, str) else None


def _session_status_kind(session: Mapping[str, Any]) -> Optional[str]:
    kind = _session_status(session).get("kind")
    return kind if isinstance(kind, str) else None


def is_forbidden_sqlite_fd_target(target: str) -> bool:
    """Return True if an open FD symlink target points to a forbidden Aurora-migrated SQLite DB."""
    if not target:
        return False
    cleaned = target.strip()
    if cleaned.endswith(" (deleted)"):
        cleaned = cleaned[: -len(" (deleted)")].rstrip()
    norm = cleaned.replace("\\", "/")
    base_path = _SIDECAR_RE.sub("", norm)
    if not base_path.endswith(".db"):
        return False
    basename = base_path.rsplit("/", 1)[-1]
    if basename in _FORBIDDEN_BASENAMES:
        return True
    if _FORBIDDEN_BOARD_DB_RE.search(base_path):
        return True
    if _FORBIDDEN_SYNC_SHADOW_RE.search(base_path):
        return True
    if _FORBIDDEN_ORIGIN_LEDGER_RE.search(base_path):
        return True
    return False


def _read_proc_environ(pid: int, proc_root: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    try:
        raw = (proc_root / str(int(pid)) / "environ").read_bytes()
    except OSError:
        return env
    for entry in raw.split(b"\0"):
        if not entry or b"=" not in entry:
            continue
        k, _, v = entry.decode("utf-8", "replace").partition("=")
        if k:
            env[k] = v
    return env


def _resolve_aurora_flags(
    *,
    pid: Optional[int],
    proc_root: Path,
    aurora_primary: Optional[bool],
    aurora_kanban: Optional[bool],
    environ: Mapping[str, str],
) -> tuple[bool, bool]:
    proc_env: Optional[dict[str, str]] = None

    def _from_proc(key: str) -> Optional[str]:
        nonlocal proc_env
        if pid is None or pid <= 0:
            return None
        if proc_env is None:
            proc_env = _read_proc_environ(pid, proc_root)
        return proc_env.get(key)

    if aurora_primary is not None:
        primary_on = bool(aurora_primary)
    elif (raw_primary := environ.get("HERMES_AURORA_PRIMARY", "")).strip() != "":  # health: allow HX002 -- inspect candidate process Aurora deployment env flags
        primary_on = _is_truthy(raw_primary)
    else:
        primary_on = _is_truthy(_from_proc("HERMES_AURORA_PRIMARY"))

    if aurora_kanban is not None:
        kanban_on = bool(aurora_kanban)
    elif (raw_kanban := environ.get("HERMES_AURORA_KANBAN", "")).strip() != "":  # health: allow HX002 -- inspect candidate process Aurora deployment env flags
        kanban_on = _is_truthy(raw_kanban)
    elif primary_on:
        kanban_on = True
    else:
        kanban_on = _is_truthy(_from_proc("HERMES_AURORA_KANBAN"))

    return primary_on, kanban_on


def _http_request_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str = "",
    payload: Optional[dict[str, Any]] = None,
    timeout: float = 1.5,
) -> tuple[Optional[int], float, Any]:
    started = time.monotonic()
    if timeout <= 0 or not path.startswith("/") or any(c in path + token for c in "\r\n"):
        return None, 0.0, None
    conn: Optional[http.client.HTTPConnection] = None
    try:
        headers: dict[str, str] = {"Connection": "close"}
        if token:
            headers["X-Hermes-Session-Token"] = token
        body_bytes: Optional[bytes] = None
        if payload is not None:
            body_bytes = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body_bytes))
        conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
        conn.request(method, path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            return status, time.monotonic() - started, None
        encoding = (resp.getheader("Content-Encoding") or "").strip().lower()
        if encoding == "gzip":
            raw = gzip.decompress(raw)
        parsed = json.loads(raw) if raw else None
        return status, time.monotonic() - started, parsed
    except (OSError, ValueError, TimeoutError, http.client.HTTPException, gzip.BadGzipFile):
        return None, time.monotonic() - started, None
    finally:
        if conn is not None:
            with contextlib.suppress(OSError, http.client.HTTPException):
                conn.close()


def _call_get(
    getter: Optional[Callable],
    host: str,
    port: int,
    path: str,
    token: str,
    timeout: float,
) -> tuple[Optional[int], float, Any]:
    if getter is not None:
        return getter(port, path, timeout)
    return _http_request_json(host, port, "GET", path, token=token, timeout=timeout)


def _call_post(
    poster: Optional[Callable],
    host: str,
    port: int,
    path: str,
    payload: dict[str, Any],
    token: str,
    timeout: float,
) -> tuple[Optional[int], float, Any]:
    if poster is not None:
        started = time.monotonic()
        res = poster(port, path, payload)
        elapsed = time.monotonic() - started
        if isinstance(res, tuple) and len(res) == 3:
            return res
        if isinstance(res, dict):
            return 200, elapsed, res
        return None, elapsed, None
    return _http_request_json(host, port, "POST", path, token=token, payload=payload, timeout=timeout)


def _check_sessions_reachable(
    *,
    getter: Optional[Callable],
    host: str,
    port: int,
    token: str,
    timeout: float,
    allow_empty_sessions: bool,
) -> tuple[dict[str, Any], list[str], Optional[list[dict[str, Any]]]]:
    started = time.monotonic()
    status, _elapsed, body = _call_get(getter, host, port, "/api/sessions?limit=100", token, timeout)
    dur = round(time.monotonic() - started, 4)
    if status != 200:
        msg = f"sessions_reachable: GET /api/sessions?limit=100 returned status={status}"
        return {"name": "sessions_reachable", "ok": False, "status": "fail", "detail": msg, "elapsed_s": dur}, [msg], None
    sessions_raw: Any = None
    if isinstance(body, dict) and isinstance(body.get("sessions"), list):
        sessions_raw = body["sessions"]
    elif isinstance(body, list):
        sessions_raw = body
    if sessions_raw is None:
        msg = "sessions_reachable: GET /api/sessions?limit=100 did not return a JSON session list"
        return {"name": "sessions_reachable", "ok": False, "status": "fail", "detail": msg, "elapsed_s": dur}, [msg], None
    if not allow_empty_sessions and len(sessions_raw) == 0:
        msg = "sessions_reachable: GET /api/sessions?limit=100 returned an empty session list"
        return {"name": "sessions_reachable", "ok": False, "status": "fail", "detail": msg, "elapsed_s": dur}, [msg], None
    if not all(isinstance(row, dict) for row in sessions_raw):
        msg = "sessions_reachable: GET /api/sessions?limit=100 contained non-object session entries"
        return {"name": "sessions_reachable", "ok": False, "status": "fail", "detail": msg, "elapsed_s": dur}, [msg], None
    return (
        {
            "name": "sessions_reachable",
            "ok": True,
            "status": "pass",
            "detail": f"HTTP 200 with {len(sessions_raw)} session(s)",
            "session_count": len(sessions_raw),
            "elapsed_s": dur,
        },
        [],
        sessions_raw,
    )


def _check_aurora_zero_sqlite_fds(
    *,
    pid: Optional[int],
    aurora_primary: bool,
    proc_root: Path,
) -> tuple[dict[str, Any], list[str]]:
    started = time.monotonic()
    if pid is None or pid <= 0:
        return (
            {
                "name": "aurora_zero_sqlite_fds",
                "ok": True,
                "status": "skip",
                "detail": "skipped (no pid provided)",
                "elapsed_s": round(time.monotonic() - started, 4),
            },
            [],
        )
    if not aurora_primary:
        return (
            {
                "name": "aurora_zero_sqlite_fds",
                "ok": True,
                "status": "skip",
                "detail": "skipped (HERMES_AURORA_PRIMARY not enabled)",
                "elapsed_s": round(time.monotonic() - started, 4),
            },
            [],
        )
    fd_dir = proc_root / str(int(pid)) / "fd"
    if not fd_dir.is_dir():
        if proc_root == Path("/proc") and not sys.platform.startswith("linux"):
            return (
                {
                    "name": "aurora_zero_sqlite_fds",
                    "ok": True,
                    "status": "skip",
                    "detail": "skipped (/proc unavailable on non-Linux platform)",
                    "elapsed_s": round(time.monotonic() - started, 4),
                },
                [],
            )
        msg = f"aurora_zero_sqlite_fds: {fd_dir} is not accessible for pid={pid}"
        return (
            {
                "name": "aurora_zero_sqlite_fds",
                "ok": False,
                "status": "fail",
                "detail": msg,
                "elapsed_s": round(time.monotonic() - started, 4),
            },
            [msg],
        )

    leaked: set[str] = set()
    scanned = 0
    try:
        entries = list(fd_dir.iterdir())
    except OSError as exc:
        msg = f"aurora_zero_sqlite_fds: cannot read {fd_dir}: {exc}"
        return (
            {
                "name": "aurora_zero_sqlite_fds",
                "ok": False,
                "status": "fail",
                "detail": msg,
                "elapsed_s": round(time.monotonic() - started, 4),
            },
            [msg],
        )
    for entry in entries:
        try:
            target = os.readlink(entry)
        except OSError:
            continue  # transient FD closed between readdir and readlink
        scanned += 1
        if is_forbidden_sqlite_fd_target(target):
            leaked.add(target)

    dur = round(time.monotonic() - started, 4)
    if leaked:
        sorted_leaks = sorted(leaked)
        preview = ", ".join(sorted_leaks[:10])
        suffix = f" (+{len(sorted_leaks) - 10} more)" if len(sorted_leaks) > 10 else ""
        msg = f"aurora_zero_sqlite_fds: pid={pid} holds {len(sorted_leaks)} forbidden SQLite FD(s): {preview}{suffix}"
        return (
            {
                "name": "aurora_zero_sqlite_fds",
                "ok": False,
                "status": "fail",
                "detail": msg,
                "leaked_fds": sorted_leaks,
                "scanned_fds": scanned,
                "elapsed_s": dur,
            },
            [msg],
        )
    return (
        {
            "name": "aurora_zero_sqlite_fds",
            "ok": True,
            "status": "pass",
            "detail": f"0 forbidden SQLite FDs across {scanned} open FD(s) on pid={pid}",
            "scanned_fds": scanned,
            "elapsed_s": dur,
        },
        [],
    )


def _panel_red_row_counts(bundle: Any) -> tuple[bool, int, int]:
    """Return (has_model, needs_you_count, stuck_count) for a session-panel bundle."""
    if not isinstance(bundle, Mapping):
        return False, 0, 0
    model = bundle.get("model")
    if not isinstance(model, Mapping):
        return False, 0, 0
    sections = model.get("sections")
    if not isinstance(sections, Mapping):
        return True, 0, 0

    def _count(val: Any) -> int:
        if isinstance(val, list):
            return len(val)
        if isinstance(val, int) and not isinstance(val, bool):
            return max(0, val)
        return 0

    return True, _count(sections.get("needs_you")), _count(sections.get("stuck"))


def _select_stuck_candidates(
    sessions: Sequence[dict[str, Any]],
    max_stuck_sample: int,
) -> list[tuple[str, int]]:
    limit = max(1, int(max_stuck_sample))
    candidates: list[tuple[str, int]] = []
    for row in sessions:
        sid = row.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        kb = _int_or_zero(row.get("kanban_blocked"))
        if kb > 0 and _session_stripe(row) == "stuck":
            candidates.append((sid, kb))
            if len(candidates) >= limit:
                break
    return candidates


def _evaluate_panel_bundles(
    candidates: Sequence[tuple[str, int]],
    bundles: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Classify failing red sessions into (cold_failures, populated_empty_failures).

    Cold sessions (``has_model=False``) occur on freshly booted backends because
    ``POST /api/plugins/session-panel/changes`` triggers background publication
    instead of computing synchronously on the HTTP read path. Populated-but-empty
    sessions (``has_model=True`` with ``needs_you=0, stuck=0``) indicate a
    published model that genuinely lacks red rows.
    """
    cold_failures: list[str] = []
    populated_empty_failures: list[str] = []
    for sid, kb in candidates:
        bundle = bundles.get(sid)
        has_model, needs_you_n, stuck_n = _panel_red_row_counts(bundle)
        if not has_model:
            cold_failures.append(
                f"no_empty_red_sessions: session {sid} has stripe='stuck' and kanban_blocked={kb} "
                f"but session-panel returned has_model={has_model}, needs_you={needs_you_n}, stuck={stuck_n}"
            )
        elif (needs_you_n + stuck_n) <= 0:
            populated_empty_failures.append(
                f"no_empty_red_sessions: session {sid} has stripe='stuck' and kanban_blocked={kb} "
                f"but session-panel returned has_model={has_model}, needs_you={needs_you_n}, stuck={stuck_n}"
            )
    return cold_failures, populated_empty_failures


def _poll_panel_changes(
    *,
    candidates: Sequence[tuple[str, int]],
    poster: Optional[Callable],
    host: str,
    port: int,
    token: str,
    deadline: float,
    poll_interval: float,
) -> tuple[Optional[int], Any, list[str], list[str], int]:
    """Poll session-panel/changes until cold models populate, a real error occurs, or deadline expires."""
    payload = {"sessions": [sid for sid, _ in candidates], "since": 0}
    attempts = 0
    status: Optional[int] = None
    body: Any = None
    cold_failures: list[str] = []
    populated_empty_failures: list[str] = []

    while True:
        attempts += 1
        left = max(0.2, deadline - time.monotonic())
        status, _elapsed, body = _call_post(
            poster, host, port, "/api/plugins/session-panel/changes", payload, token, left
        )
        if status == 503:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                break
            time.sleep(min(poll_interval, remaining))
            continue
        if status != 200 or not isinstance(body, dict) or body.get("profile_unsupported") is True:
            break
        bundles = body.get("bundles")
        if not isinstance(bundles, dict):
            break
        cold_failures, populated_empty_failures = _evaluate_panel_bundles(candidates, bundles)
        if not cold_failures or populated_empty_failures:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            break
        time.sleep(min(poll_interval, remaining))

    return status, body, cold_failures, populated_empty_failures, attempts


def _check_no_empty_red_sessions(
    *,
    sessions: Optional[Sequence[dict[str, Any]]],
    poster: Optional[Callable],
    host: str,
    port: int,
    token: str,
    deadline: float,
    max_stuck_sample: int,
    panel_poll_interval_s: Optional[float] = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    started = time.monotonic()
    if sessions is None:
        return (
            {
                "name": "no_empty_red_sessions",
                "ok": True,
                "status": "skip",
                "detail": "skipped (/api/sessions did not succeed)",
                "elapsed_s": round(time.monotonic() - started, 4),
            },
            [],
            [],
        )

    candidates = _select_stuck_candidates(sessions, max_stuck_sample)
    if not candidates:
        return (
            {
                "name": "no_empty_red_sessions",
                "ok": True,
                "status": "pass",
                "detail": "0 stuck+blocked sessions in sample",
                "sampled": 0,
                "elapsed_s": round(time.monotonic() - started, 4),
            },
            [],
            [],
        )

    raw_interval = DEFAULT_PANEL_POLL_INTERVAL_S if panel_poll_interval_s is None else panel_poll_interval_s
    poll_interval = max(0.01, float(raw_interval))
    status, body, cold_failures, populated_empty_failures, attempts = _poll_panel_changes(
        candidates=candidates,
        poster=poster,
        host=host,
        port=port,
        token=token,
        deadline=deadline,
        poll_interval=poll_interval,
    )

    dur = round(time.monotonic() - started, 4)
    if status != 200 or not isinstance(body, dict):
        msg = f"no_empty_red_sessions: POST /api/plugins/session-panel/changes returned status={status}"
        return (
            {
                "name": "no_empty_red_sessions",
                "ok": False,
                "status": "fail",
                "detail": msg,
                "attempts": attempts,
                "elapsed_s": dur,
            },
            [msg],
            [],
        )
    if body.get("profile_unsupported") is True:
        warn = "no_empty_red_sessions: session-panel returned profile_unsupported=true"
        return (
            {"name": "no_empty_red_sessions", "ok": True, "status": "warn", "detail": warn, "elapsed_s": dur},
            [],
            [warn],
        )
    if not isinstance(body.get("bundles"), dict):
        msg = "no_empty_red_sessions: session-panel/changes response missing 'bundles' dict"
        return (
            {
                "name": "no_empty_red_sessions",
                "ok": False,
                "status": "fail",
                "detail": msg,
                "attempts": attempts,
                "elapsed_s": dur,
            },
            [msg],
            [],
        )

    failures = populated_empty_failures + cold_failures
    if failures:
        return (
            {
                "name": "no_empty_red_sessions",
                "ok": False,
                "status": "fail",
                "detail": failures[0],
                "sampled": len(candidates),
                "empty_count": len(failures),
                "attempts": attempts,
                "elapsed_s": dur,
            },
            failures,
            [],
        )

    suffix = f" (after {attempts} attempts)" if attempts > 1 else ""
    return (
        {
            "name": "no_empty_red_sessions",
            "ok": True,
            "status": "pass",
            "detail": f"verified {len(candidates)} red blocked session(s) have needs_you/stuck rows{suffix}",
            "sampled": len(candidates),
            "attempts": attempts,
            "elapsed_s": dur,
        },
        [],
        [],
    )


def _validate_external_card_eta(
    sid: str,
    idx: int,
    entry: Any,
    failures: list[str],
) -> None:
    if not isinstance(entry, dict):
        failures.append(
            f"timers_and_eta_invariants: session {sid} kanban_external_cards[{idx}] is not an object"
        )
        return
    eta = entry.get("eta")
    if eta is None:
        return
    if not isinstance(eta, dict):
        failures.append(
            f"timers_and_eta_invariants: session {sid} kanban_external_cards[{idx}].eta is not an object"
        )
        return
    wk = eta.get("wait_kind")
    if wk not in VALID_WAIT_KINDS:
        failures.append(
            f"timers_and_eta_invariants: session {sid} kanban_external_cards[{idx}].eta "
            f"has invalid wait_kind={wk!r}"
        )
    ws = eta.get("waited_since")
    if not _is_positive_finite(ws):
        failures.append(
            f"timers_and_eta_invariants: session {sid} kanban_external_cards[{idx}].eta "
            f"has invalid waited_since={ws!r}"
        )


def _check_timers_and_eta(
    *,
    sessions: Optional[Sequence[dict[str, Any]]],
) -> tuple[dict[str, Any], list[str]]:
    started = time.monotonic()
    if sessions is None:
        return (
            {
                "name": "timers_and_eta_invariants",
                "ok": True,
                "status": "skip",
                "detail": "skipped (/api/sessions did not succeed)",
                "elapsed_s": round(time.monotonic() - started, 4),
            },
            [],
        )

    failures: list[str] = []
    timed_checked = 0
    external_checked = 0
    delivery_only_checked = 0

    for row in sessions:
        sid = str(row.get("id") or "<unknown>")
        kb = _int_or_zero(row.get("kanban_blocked"))
        kr = _int_or_zero(row.get("kanban_running"))

        if kr > 0 or kb > 0:
            timed_checked += 1
            timed = row.get("kanban_timed_cards")
            if not isinstance(timed, list) or len(timed) == 0:
                failures.append(
                    f"timers_and_eta_invariants: session {sid} has kanban_running={kr}, kanban_blocked={kb} "
                    f"but missing/empty kanban_timed_cards"
                )
            else:
                for idx, entry in enumerate(timed):
                    if not isinstance(entry, dict) or not _is_positive_finite(entry.get("since")):
                        bad_val = entry.get("since") if isinstance(entry, dict) else type(entry).__name__
                        failures.append(
                            f"timers_and_eta_invariants: session {sid} kanban_timed_cards[{idx}] "
                            f"has invalid since={bad_val!r}"
                        )

        ext_cards = row.get("kanban_external_cards")
        if ext_cards is not None:
            if not isinstance(ext_cards, list):
                failures.append(
                    f"timers_and_eta_invariants: session {sid} has non-list kanban_external_cards"
                )
            elif len(ext_cards) > 0:
                external_checked += 1
                for idx, entry in enumerate(ext_cards):
                    _validate_external_card_eta(sid, idx, entry, failures)

                ext_down = _int_or_zero(row.get("kanban_external_down"))
                muted = bool(row.get("muted"))
                status_kind = _session_status_kind(row)
                if (
                    kb == 0
                    and kr == 0
                    and ext_down == 0
                    and not muted
                    and status_kind not in ("muted", "decision", "running")
                ):
                    delivery_only_checked += 1
                    stripe = _session_stripe(row)
                    if stripe != "external":
                        failures.append(
                            f"timers_and_eta_invariants: delivery-wait-only session {sid} "
                            f"has stripe={stripe!r}, expected 'external'"
                        )

    dur = round(time.monotonic() - started, 4)
    if failures:
        return (
            {
                "name": "timers_and_eta_invariants",
                "ok": False,
                "status": "fail",
                "detail": failures[0],
                "timed_checked": timed_checked,
                "external_checked": external_checked,
                "delivery_only_checked": delivery_only_checked,
                "elapsed_s": dur,
            },
            failures,
        )
    return (
        {
            "name": "timers_and_eta_invariants",
            "ok": True,
            "status": "pass",
            "detail": (
                f"verified {timed_checked} active/blocked timed session(s), "
                f"{external_checked} external-wait session(s) ({delivery_only_checked} delivery-wait-only)"
            ),
            "timed_checked": timed_checked,
            "external_checked": external_checked,
            "delivery_only_checked": delivery_only_checked,
            "elapsed_s": dur,
        },
        [],
    )


def _check_lanes_fleet_sanity(
    *,
    getter: Optional[Callable],
    host: str,
    port: int,
    token: str,
    timeout: float,
    aurora_kanban: bool,
) -> tuple[dict[str, Any], list[str], list[str]]:
    started = time.monotonic()
    status, _elapsed, body = _call_get(getter, host, port, "/api/plugins/lanes/v1/lanes", token, timeout)
    dur = round(time.monotonic() - started, 4)
    if status != 200 or not isinstance(body, dict):
        msg = f"lanes_fleet_sanity: GET /api/plugins/lanes/v1/lanes returned status={status}"
        return (
            {"name": "lanes_fleet_sanity", "ok": False, "status": "fail", "detail": msg, "elapsed_s": dur},
            [msg],
            [],
        )

    source = body.get("source")
    if aurora_kanban and source != "aurora":
        msg = f"lanes_fleet_sanity: expected source='aurora' when Aurora enabled, got source={source!r}"
        return (
            {
                "name": "lanes_fleet_sanity",
                "ok": False,
                "status": "fail",
                "detail": msg,
                "source": source,
                "elapsed_s": dur,
            },
            [msg],
            [],
        )

    totals = body.get("totals") if isinstance(body.get("totals"), dict) else {}
    sidebar = body.get("sidebar") if isinstance(body.get("sidebar"), dict) else {}
    lanes_map = body.get("lanes") if isinstance(body.get("lanes"), dict) else {}

    online_workers = _int_or_zero(body.get("online_workers")) or _int_or_zero(totals.get("online_workers"))
    fleet_cap = _int_or_zero(totals.get("fleet_cap")) or _int_or_zero(sidebar.get("fleet_cap"))
    running = _int_or_zero(totals.get("running"))
    if "ready" in totals:
        unblocked_ready = _int_or_zero(totals.get("ready"))
    else:
        unblocked_ready = sum(
            _int_or_zero(lane.get("ready"))
            for lane in lanes_map.values()
            if isinstance(lane, dict) and not lane.get("paused")
        )

    warnings: list[str] = []
    if (online_workers > 0 or fleet_cap > 0) and unblocked_ready > 0 and running == 0:
        warnings.append(
            f"lanes_fleet_sanity: online worker capacity present "
            f"(online_workers={online_workers}, fleet_cap={fleet_cap}) with "
            f"{unblocked_ready} unblocked ready card(s) while running=0"
        )

    check_status = "warn" if warnings else "pass"
    detail = (
        warnings[0]
        if warnings
        else f"HTTP 200 (source={source!r}, running={running}, ready={unblocked_ready}, fleet_cap={fleet_cap})"
    )
    return (
        {
            "name": "lanes_fleet_sanity",
            "ok": True,
            "status": check_status,
            "detail": detail,
            "source": source,
            "running": running,
            "ready": unblocked_ready,
            "fleet_cap": fleet_cap,
            "elapsed_s": dur,
        },
        [],
        warnings,
    )


def run_canary(
    *,
    port: int,
    token: str = "",
    token_file: Optional[str | Path] = None,
    pid: Optional[int] = None,
    host: str = DEFAULT_HOST,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    aurora_primary: Optional[bool] = None,
    aurora_kanban: Optional[bool] = None,
    proc_root: str | Path = "/proc",
    max_stuck_sample: int = DEFAULT_MAX_STUCK_SAMPLE,
    allow_empty_sessions: bool = False,
    panel_poll_interval_s: Optional[float] = None,
    get: Optional[Callable] = None,
    post: Optional[Callable] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Run all read-only Desktop invariants against a candidate backend and return a structured report."""
    started = time.monotonic()
    deadline = started + max(0.2, float(timeout_s))
    env = os.environ if environ is None else environ
    proc_path = Path(proc_root)

    resolved_token = token
    if not resolved_token and token_file is not None:
        resolved_token = Path(token_file).read_text(encoding="utf-8-sig").strip()

    primary_on, kanban_on = _resolve_aurora_flags(
        pid=pid,
        proc_root=proc_path,
        aurora_primary=aurora_primary,
        aurora_kanban=aurora_kanban,
        environ=env,
    )

    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    warnings: list[str] = []

    # (a) API reachability & non-empty sessions
    # Cold Aurora /api/sessions?limit=100 responses (~370 KB) can take ~1.7-2.5s on a freshly
    # booted backend, so allow up to 5.0s out of the 15s canary budget instead of clipping at 1.5s.
    a_timeout = max(0.2, min(5.0, deadline - time.monotonic()))
    a_check, a_fail, sessions = _check_sessions_reachable(
        getter=get,
        host=host,
        port=port,
        token=resolved_token,
        timeout=a_timeout,
        allow_empty_sessions=allow_empty_sessions,
    )
    checks.append(a_check)
    failures.extend(a_fail)

    # (b) Aurora Zero-SQLite FD check
    b_check, b_fail = _check_aurora_zero_sqlite_fds(
        pid=pid,
        aurora_primary=primary_on,
        proc_root=proc_path,
    )
    checks.append(b_check)
    failures.extend(b_fail)

    # (c) No empty red sessions (reserve 3.0s for lanes check when budget allows)
    now = time.monotonic()
    panel_deadline = max(now + 0.2, deadline - 3.0) if (deadline - now) > 3.5 else deadline
    c_check, c_fail, c_warn = _check_no_empty_red_sessions(
        sessions=sessions,
        poster=post,
        host=host,
        port=port,
        token=resolved_token,
        deadline=panel_deadline,
        max_stuck_sample=max_stuck_sample,
        panel_poll_interval_s=panel_poll_interval_s,
    )
    checks.append(c_check)
    failures.extend(c_fail)
    warnings.extend(c_warn)

    # (d) Timers & runtime estimates
    d_check, d_fail = _check_timers_and_eta(sessions=sessions)
    checks.append(d_check)
    failures.extend(d_fail)

    # (e) Lanes & fleet sanity
    e_timeout = max(0.2, min(3.0, deadline - time.monotonic()))
    e_check, e_fail, e_warn = _check_lanes_fleet_sanity(
        getter=get,
        host=host,
        port=port,
        token=resolved_token,
        timeout=e_timeout,
        aurora_kanban=kanban_on,
    )
    checks.append(e_check)
    failures.extend(e_fail)
    warnings.extend(e_warn)

    return {
        "ok": len(failures) == 0,
        "elapsed_s": round(time.monotonic() - started, 4),
        "checks": checks,
        "failures": failures,
        "warnings": warnings,
    }


def _default_token_file() -> Optional[Path]:
    candidate = Path.home() / ".hermes" / "desktop-ssh" / "always-on" / "token"
    return candidate if candidate.is_file() else None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m hermes_cli.desktop_invariant_canary",
        description="Read-only pre-rollover Desktop invariant canary for always-on backends.",
    )
    parser.add_argument("--port", type=int, required=True, help="Candidate backend loopback port (e.g. 9149).")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Backend host (default: {DEFAULT_HOST}).")
    parser.add_argument("--token", default="", help="Session auth token (X-Hermes-Session-Token).")
    parser.add_argument("--token-file", default=None, help="Path to file containing the session auth token.")
    parser.add_argument("--pid", type=int, default=None, help="Candidate backend PID for /proc/<pid>/fd check.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="Total canary timeout in seconds.")
    parser.add_argument("--proc", default="/proc", help="Path to procfs root (default: /proc).")
    parser.add_argument("--max-stuck-sample", type=int, default=DEFAULT_MAX_STUCK_SAMPLE,
                        help="Maximum stuck+blocked sessions to verify via session-panel/changes.")
    parser.add_argument("--allow-empty-sessions", action="store_true",
                        help="Allow an empty session list from /api/sessions.")
    parser.add_argument("--aurora-primary", dest="aurora_primary", action="store_true", default=None,
                        help="Force Aurora primary mode on (enables zero-SQLite FD check when --pid is given).")
    parser.add_argument("--no-aurora-primary", dest="aurora_primary", action="store_false",
                        help="Force Aurora primary mode off.")
    parser.add_argument("--aurora-kanban", dest="aurora_kanban", action="store_true", default=None,
                        help="Require source=='aurora' on /api/plugins/lanes/v1/lanes.")
    parser.add_argument("--no-aurora-kanban", dest="aurora_kanban", action="store_false",
                        help="Do not require source=='aurora' on /api/plugins/lanes/v1/lanes.")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    token = args.token or os.environ.get("HERMES_DASHBOARD_SESSION_TOKEN", "").strip()
    token_file = args.token_file
    if not token and not token_file:
        default_file = _default_token_file()
        if default_file is not None:
            token_file = str(default_file)

    try:
        report = run_canary(
            port=args.port,
            token=token,
            token_file=token_file,
            pid=args.pid,
            host=args.host,
            timeout_s=args.timeout,
            aurora_primary=args.aurora_primary,
            aurora_kanban=args.aurora_kanban,
            proc_root=args.proc,
            max_stuck_sample=args.max_stuck_sample,
            allow_empty_sessions=args.allow_empty_sessions,
        )
    except OSError as exc:
        report = {
            "ok": False,
            "elapsed_s": 0.0,
            "checks": [],
            "failures": [f"canary setup error: {exc}"],
            "warnings": [],
        }

    indent = 2 if args.pretty else None
    print(json.dumps(report, indent=indent))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
