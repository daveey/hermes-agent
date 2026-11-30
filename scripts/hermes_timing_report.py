#!/usr/bin/env python3
"""Summarize Hermes gateway execution timings and bottlenecks from local telemetry. [daveey]

Reads ``<HERMES_HOME>/run/loop-accounting/<pid>.json`` (including ``execution_timings``,
``http``, ``loops``, ``residual``, ``gc``, and ``slow_callbacks``) and
``<HERMES_HOME>/logs/request-stages-<pid>.jsonl`` without opening any SQLite DB
or mutating runtime state.
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
import sys
from typing import Any


def _pct(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * q))
    return sorted_vals[idx]


def summarize_loop_accounting(path: Path, *, top: int = 15) -> str:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    lines: list[str] = []
    proc = data.get("process") or {}
    role = data.get("role", "?")
    pid = data.get("pid", "?")
    uptime = float(data.get("uptime_s") or 0.0)
    cpu_s = float(proc.get("cpu_s") or 0.0)
    acct_s = float(proc.get("accounted_cpu_s") or 0.0)
    cores = (cpu_s / uptime) if uptime > 0 else 0.0
    lines.append(
        f"=== {path.name} (role={role} pid={pid} uptime={uptime:.0f}s "
        f"cpu={cpu_s:.1f}s [{cores:.2f} cores] accounted={acct_s:.1f}s) ==="
    )

    gc_gens = (data.get("gc") or {}).get("generations") or {}
    if gc_gens:
        parts = [
            f"gen{g}: runs={st.get('runs', 0)} wall={st.get('wall_s', 0):.2f}s max={st.get('max_wall_s', 0)*1000:.0f}ms"
            for g, st in sorted(gc_gens.items())
        ]
        lines.append("  GC: " + " | ".join(parts))

    exec_t = data.get("execution_timings") or {}
    cats = exec_t.get("categories") or {}
    for cat in ("http", "api_server", "rpc", "turn_stages", "control"):
        c_data = cats.get(cat) or {}
        keys = c_data.get("keys") or {}
        if not keys:
            continue
        tot = c_data.get("totals") or {}
        lines.append(
            f"\n  [execution_timings.{cat}] total={tot.get('count', 0)} "
            f"errs={tot.get('errors', 0)} p50={tot.get('p50_ms')}ms p90={tot.get('p90_ms')}ms "
            f"max={tot.get('wall_ms_max', 0):.1f}ms"
        )
        ranked = sorted(keys.items(), key=lambda kv: -float(kv[1].get("wall_ms_sum") or 0.0))[:top]
        for k, st in ranked:
            lines.append(
                f"    {k:50s} n={st.get('count', 0):5d} err={st.get('errors', 0):3d} "
                f"p50={st.get('p50_ms')!s:6s} p90={st.get('p90_ms')!s:6s} "
                f"max={st.get('wall_ms_max', 0):7.1f}ms sum={st.get('wall_ms_sum', 0)/1000:7.2f}s "
                f"q_max={st.get('queue_ms_max', 0):6.1f}ms"
            )

    slow_spans = exec_t.get("slow_spans") or []
    if slow_spans:
        lines.append(f"\n  [recent slow_spans] (last {min(len(slow_spans), top)} of {len(slow_spans)})")
        for s in slow_spans[-top:]:
            lines.append(
                f"    {s.get('category', '?'):11s} {s.get('key', '?'):44s} "
                f"wall={s.get('wall_ms', 0):7.1f}ms cpu={s.get('cpu_ms', 0):6.1f}ms "
                f"ttfb={s.get('ttfb_ms', 0):6.1f}ms q={s.get('queue_ms', 0):6.1f}ms"
            )

    loops = data.get("loops") or {}
    if loops:
        lines.append(f"\n  [top {top} loops by CPU]")
        for name, st in sorted(loops.items(), key=lambda kv: -float(kv[1].get("cpu_s") or 0.0))[:top]:
            runs = int(st.get("runs") or 0)
            wall = float(st.get("wall_s") or 0.0)
            avg_ms = (wall / runs * 1000.0) if runs else 0.0
            lines.append(
                f"    {name:50s} runs={runs:6d} cpu={st.get('cpu_s', 0):7.2f}s "
                f"wall={wall:8.2f}s avg={avg_ms:7.1f}ms max_cpu={st.get('cpu_max_s', 0)*1000:7.1f}ms"
            )

    fams = (data.get("residual") or {}).get("families") or {}
    if fams:
        unacct = [
            (fn, st) for fn, st in fams.items() if float(st.get("unaccounted_cpu_s") or 0.0) > 0.5
        ]
        if unacct:
            lines.append("\n  [unaccounted CPU by thread family]")
            for fn, st in sorted(unacct, key=lambda kv: -float(kv[1].get("unaccounted_cpu_s") or 0.0))[:10]:
                lines.append(
                    f"    {fn:42s} cpu={st.get('cpu_s', 0):7.2f}s "
                    f"acct={st.get('accounted_cpu_s', 0):7.2f}s unacct={st.get('unaccounted_cpu_s', 0):7.2f}s"
                )
    return "\n".join(lines)


def summarize_request_stages(path: Path) -> str:
    reqs: dict[str, dict[str, Any]] = {}
    reads: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        stage = row.get("stage", "")
        rid = row.get("id")
        if not rid or stage.startswith("turn."):
            continue
        p = row.get("path", "?")
        rec = reqs.setdefault(rid, {"path": p, "stages": {}, "bytes": 0})
        if "mono_ns" in row:
            rec["stages"][stage] = row["mono_ns"]
        if "bytes" in row:
            rec["bytes"] = max(rec["bytes"], int(row["bytes"]))
        read_id = row.get("read_id")
        if read_id:
            rd = reads.setdefault(read_id, {"path": p, "phases": {}})
            if stage in ("read_phase_start", "read_phase_end"):
                ph = row.get("phase")
                rd["phases"].setdefault(ph, {})[stage] = (row.get("mono_ns"), row.get("thread_cpu_ns"))

    lines = [f"\n=== Request Stages: {path.name} ({path.stat().st_size / 1e6:.2f} MB) ==="]
    by_path: dict[str, list[tuple[float, float, int]]] = collections.defaultdict(list)
    for rec in reqs.values():
        s = rec["stages"]
        if "ingress" in s and "app_exit" in s:
            tot = (s["app_exit"] - s["ingress"]) / 1e6
            hd = (s["response_start"] - s["handler_dispatch"]) / 1e6 if ("response_start" in s and "handler_dispatch" in s) else 0.0
            by_path[rec["path"]].append((tot, hd, rec["bytes"]))
    for p, vals in sorted(by_path.items(), key=lambda kv: -len(kv[1])):
        tots = sorted(v[0] for v in vals)
        hds = sorted(v[1] for v in vals)
        avg_kb = sum(v[2] for v in vals) / len(vals) / 1024.0
        lines.append(
            f"  {p:40s} n={len(tots):5d} p50={_pct(tots, 0.5):7.1f}ms "
            f"p90={_pct(tots, 0.9):7.1f}ms p99={_pct(tots, 0.99):7.1f}ms "
            f"max={tots[-1]:7.1f}ms hd_p90={_pct(hds, 0.9):7.1f}ms avg_kb={avg_kb:6.1f}"
        )

    phases: dict[tuple[str, str], list[tuple[float, float]]] = collections.defaultdict(list)
    for rd in reads.values():
        for ph, d in rd["phases"].items():
            if "read_phase_start" in d and "read_phase_end" in d:
                w = (d["read_phase_end"][0] - d["read_phase_start"][0]) / 1e6
                c = (d["read_phase_end"][1] - d["read_phase_start"][1]) / 1e6
                phases[(rd["path"], str(ph))].append((w, c))
    if phases:
        lines.append("  Read phases:")
        for (p, ph), vals in sorted(phases.items()):
            w = sorted(v[0] for v in vals)
            c = sorted(v[1] for v in vals)
            lines.append(
                f"    {p} [{ph}]: n={len(w):4d} wall_p50={_pct(w, 0.5):6.1f}ms "
                f"p90={_pct(w, 0.9):6.1f}ms max={w[-1]:7.1f}ms cpu_p90={_pct(c, 0.9):6.1f}ms"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize Hermes gateway execution timings and bottlenecks.")
    parser.add_argument("--home", type=Path, default=Path.home() / ".hermes", help="Hermes home directory")
    parser.add_argument("--pid", type=int, default=None, help="Filter to a single process PID")
    parser.add_argument("--top", type=int, default=15, help="Rows per section")
    args = parser.parse_args(argv)

    la_dir = args.home / "run" / "loop-accounting"
    if la_dir.is_dir():
        files = sorted(la_dir.glob("*.json"), key=lambda p: -p.stat().st_mtime)
        if args.pid is not None:
            files = [p for p in files if p.stem == str(args.pid)]
        for f in files[:3]:
            print(summarize_loop_accounting(f, top=args.top))
    else:
        print(f"No loop-accounting directory at {la_dir}", file=sys.stderr)

    log_dir = args.home / "logs"
    if log_dir.is_dir():
        pattern = f"request-stages-{args.pid}.jsonl" if args.pid is not None else "request-stages-*.jsonl"
        logs = [p for p in sorted(log_dir.glob(pattern), key=lambda p: -p.stat().st_mtime) if "desktop" not in p.name]
        for lf in logs[:2]:
            print(summarize_request_stages(lf))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
