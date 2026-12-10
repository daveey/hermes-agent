"""Run with ``python -m scripts.deploy_smoke --mods-dir /path/to/hermes-mods``.

No live home, credentials, gateway, cron, MCP, inference, or external network.
This boots the real HTTP application with lifespan services disabled, NOT a
full gateway/lifecycle acceptance test. Missing/broken real mods fail closed.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def run(mods_dir: Path) -> dict:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hermes-deploy-smoke-") as scratch:
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(HOME=scratch, USERPROFILE=scratch, HERMES_HOME=str(Path(scratch) / "hermes"),
                   TMPDIR=scratch, TEMP=scratch, TMP=scratch, PYTHONDONTWRITEBYTECODE="1",
                   HERMES_DISABLE_LAZY_INSTALLS="1", HERMES_TEST_ISOLATION="1",
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fsmonitor", GIT_CONFIG_VALUE_0="false")
        # A release/dev launcher can supply locked dependency overlays in sys.path.
        # Preserve only that import closure, never its credentials or live home.
        roots = [os.path.abspath(p) for p in sys.path]
        worker = (f"import sys, runpy; sys.path[:] = {roots!r}; "
                  f"sys.argv = ['scripts.deploy_smoke.worker', {str(mods_dir.resolve())!r}]; "
                  "runpy.run_module('scripts.deploy_smoke.worker', run_name='__main__')")
        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-c", worker],
                cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True,
                text=True, timeout=9, check=False,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "offline smoke exceeded 9s deadline"}
    try:
        result = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        result = {"ok": False, "error": "smoke worker produced no JSON result"}
    if proc.returncode:
        result.update(ok=False, worker_exit=proc.returncode, stderr=proc.stderr[-2000:])
    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mods-dir", type=Path, default=Path.home() / "code" / "hermes-mods")
    args = parser.parse_args(argv)
    result = run(args.mods_dir)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
