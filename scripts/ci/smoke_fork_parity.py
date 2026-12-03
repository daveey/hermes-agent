#!/usr/bin/env python3
"""Live post-cutover/upstream-sync parity smoke check for hub + Aurora + hermes-mods.

Verifies the runtime integrations that mocked unit tests do not cover:
  1. ``tui_gateway.startup_resume`` is importable and enabled for boot recovery.
  2. ``hermes-mods`` ``session-panel`` lists Aurora canonical ``'running'`` status (not ``'in_progress'``).
  3. Aurora cold-session control authorization succeeds on an unmounted desktop session
     (catching regressions like missing ``_authorize_aurora_cold_control`` -> 404).

Run locally on a hub host (`python3 scripts/ci/smoke_fork_parity.py --mods-dir ~/code/hermes-mods`)
or remotely (`python3 scripts/ci/smoke_fork_parity.py --ssh ubuntu@100.104.201.88`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import shlex
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass
from types import SimpleNamespace
from typing import Any

REPO = pathlib.Path(__file__).resolve().parent.parent.parent


@dataclass(frozen=True)
class SmokeResult:
    name: str
    ok: bool
    detail: str


def check_mods_session_panel(mods_dir: pathlib.Path) -> SmokeResult:
    """Verify session-panel lists Aurora's canonical 'running' status when present."""
    plugin_api = mods_dir / "plugins" / "session-panel" / "dashboard" / "plugin_api.py"
    if not plugin_api.is_file():
        return SmokeResult("mods_session_panel", False, f"missing {plugin_api}")
    source = plugin_api.read_text(encoding="utf-8-sig")
    for line in source.splitlines():
        if "_DEFAULT_LISTED_STATUSES" in line and "=" in line:
            if "'in_progress'" in line:
                return SmokeResult("mods_session_panel", False, f"legacy 'in_progress' in {line.strip()}")
            if "'running'" in line:
                return SmokeResult("mods_session_panel", True, line.strip())
    return SmokeResult("mods_session_panel", False, "_DEFAULT_LISTED_STATUSES with 'running' not found")


def check_startup_resume() -> SmokeResult:
    """Verify startup_resume is importable and configured cleanly."""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from hermes_cli.config import load_config
    from tui_gateway import startup_resume

    cfg = load_config()
    enabled, _, _, _ = startup_resume._settings(cfg)
    return SmokeResult("startup_resume", bool(enabled), f"importable (resume_on_startup={enabled})")


def _cold_desktop_record(store: Any, session_id: str | None) -> tuple[str | None, Any]:
    from persistence.conversation.sessions import SessionQuery, SessionWindow

    if session_id:
        return session_id, store.sessions.get(session_id)
    entries = store.sessions.list_sessions(SessionQuery(), SessionWindow(limit=50))
    rows = getattr(entries, "rows", None) or getattr(entries, "sessions", None) or entries
    for entry in rows:
        session = getattr(entry, "session", None)
        sid = getattr(session, "session_id", None) if session is not None else (
            getattr(entry, "session_id", None) or getattr(entry, "id", None)
        )
        rec = store.sessions.get(sid) if sid else None
        if rec and not rec.archived and rec.source == "desktop" and not str(sid).startswith("local-"):
            return sid, rec
    return None, None


def check_cold_aurora_archive(session_id: str | None = None, *, mutate: bool = False) -> SmokeResult:
    """Verify Aurora cold-session control auth (and optional idempotent archive RPC through live gateway)."""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from dataclasses import replace

    from gateway.owner_identity import host_owner_subject
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_mutations import _authorize_control
    from hermes_constants import get_hermes_home
    from persistence_assembly import open_persistence_reader

    home = get_hermes_home()
    resolved_home = str(home.expanduser().resolve())
    with open_persistence_reader(home, check_drift=False) as store:
        target_id, rec = _cold_desktop_record(store, session_id)
        if not target_id or rec is None:
            detail = f"session {session_id} not found" if session_id else "no unarchived cold desktop session found"
            return SmokeResult("aurora_cold_archive", False, detail)
        row = rec.as_session_row()
        rev = int(row.get("runtime_revision") or row.get("mutation_revision") or row.get("revision") or 0)
        actor = SessionActor(
            subject=host_owner_subject(),
            profile_id=resolved_home,
            capabilities=frozenset({"session:read", "session:control", "session:create"}),
            transport_id="http",
        )
        ref = SessionRef(resolved_home, target_id)
        authority = SimpleNamespace(profile_id=resolved_home, retired=False, sessions={}, persistence=store)
        params: dict[str, Any] = {
            "session_id": target_id,
            "request_id": f"smoke-cold-archive-{uuid.uuid4().hex[:8]}",
            "expected_revision": rev,
            "operation": "archive",
            "payload": {"archived": bool(row.get("archived"))},
        }
        _authorize_control(authority, actor, ref, params)
        if not mutate:
            return SmokeResult("aurora_cold_archive", True, f"authorized cold control for {target_id} (rev={rev})")

    from hermes_cli.gateway_client import connect_gateway
    from hermes_cli.gateway_runtime import discover_gateway_endpoint

    discovery = discover_gateway_endpoint(home, timeout=1.5)
    endpoint = discovery.endpoint
    if endpoint is None:
        reason = discovery.reason_code or discovery.state
        return SmokeResult("aurora_cold_archive", False, f"gateway RPC unavailable ({reason}: {discovery.detail})")
    if not getattr(endpoint, "control_home", True):
        endpoint = replace(endpoint, control_home=resolved_home)
    call = {k: params[k] for k in ("session_id", "request_id", "expected_revision", "operation", "payload")}

    async def _rpc_mutate() -> Any:
        async with connect_gateway(endpoint=endpoint, subject=None) as client:
            return await client.rpc("session.mutate", **call)

    out = asyncio.run(_rpc_mutate())
    return SmokeResult("aurora_cold_archive", True, f"gateway RPC archive={params['payload']['archived']} -> {out}")


def run_local(args: argparse.Namespace) -> list[SmokeResult]:
    mods_dir = pathlib.Path(args.mods_dir) if args.mods_dir else (pathlib.Path.home() / "code" / "hermes-mods")
    results = [check_startup_resume(), check_mods_session_panel(mods_dir)]
    if os.environ.get("HERMES_AURORA_SESSIONS") == "1" or args.require_aurora:
        results.append(check_cold_aurora_archive(args.session_id, mutate=args.mutate_gateway))
    return results


def _run_remote(host: str, args: argparse.Namespace) -> tuple[int, str]:
    mods_expr = shlex.quote(str(args.mods_dir)) if args.mods_dir else '"$HOME/code/hermes-mods"'
    extra_flags: list[str] = []
    if args.session_id:
        extra_flags.extend(["--session-id", shlex.quote(args.session_id)])
    if args.mutate_gateway:
        extra_flags.append("--mutate-gateway")
    if args.json:
        extra_flags.append("--json")
    remote_script = "\n".join([
        "set -euo pipefail",
        "set -a; [ -f ~/.hermes/aurora-cp.env ] && source ~/.hermes/aurora-cp.env; set +a",
        'export HERMES_AURORA_SESSIONS=1 HERMES_AURORA_CP_URL="${HERMES_AURORA_CP_URL:-http://127.0.0.1:8780}" '
        "HERMES_AURORA_PRIMARY=1 HERMES_AURORA_KANBAN=1",
        " ".join([
            "/home/ubuntu/.hermes/hermes-agent/.venv/bin/python",
            "/home/ubuntu/.hermes/hermes-agent/scripts/ci/smoke_fork_parity.py",
            "--mods-dir",
            mods_expr,
            "--require-aurora",
            *extra_flags,
        ]),
    ]) + "\n"
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", host, "bash", "-ls"],
        input=remote_script, capture_output=True, text=True, check=False, timeout=60,
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh", help="Run smoke verification on remote host (e.g. ubuntu@100.104.201.88)")
    parser.add_argument("--mods-dir", default=None, help="Path to hermes-mods checkout (defaults to ~/code/hermes-mods)")
    parser.add_argument("--session-id", help="Specific cold Aurora desktop session ID to verify")
    parser.add_argument("--require-aurora", action="store_true", help="Fail if Aurora session check is skipped")
    parser.add_argument("--mutate-gateway", action="store_true",
                        help="Also send idempotent archive RPC through live gateway")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    args = parser.parse_args(argv)

    if args.ssh:
        rc, output = _run_remote(args.ssh, args)
        print(output)
        return rc

    results = run_local(args)
    ok = all(r.ok for r in results)
    if args.json:
        print(json.dumps({"ok": ok, "results": [asdict(r) for r in results]}, indent=2))
    else:
        for r in results:
            mark = "OK" if r.ok else "FAIL"
            print(f"[{mark}] {r.name}: {r.detail}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
