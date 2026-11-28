"""Paired changing-write CPU benchmark with independent baseline/candidate memos.

--baseline is the original hermes_state_rank_memo.py saved from the base SHA.
Both modes read the SAME SQLite snapshot after each write, in alternating order.
Every complete projected page is checked against the memo-disabled exact oracle.
This synthetic Desktop-shaped benchmark does not claim live-server acceptance.
"""
import argparse
from collections import OrderedDict
import importlib.util
import json
from pathlib import Path
import random
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--baseline', required=True)
    parser.add_argument('--rounds', type=int, default=100)
    parser.add_argument('--size', type=int, default=5000)
    args = parser.parse_args()
    import hermes_state_rank_memo as candidate
    import hermes_state_recency as recency
    from hermes_state import SessionDB
    from scripts.benchmark_rank_memo import seed, read, SLICES

    spec = importlib.util.spec_from_file_location('baseline_rank_memo', args.baseline)
    assert spec is not None and spec.loader is not None
    baseline = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = baseline
    spec.loader.exec_module(baseline)
    modes = dict(baseline=baseline, dependencies=candidate)
    stores = {name: OrderedDict() for name in modes}
    samples = {name: [] for name in modes}
    counts = {name: [] for name in modes}
    cold = {}

    def activate(name):
        sys.modules['hermes_state_rank_memo'] = modes[name]
        recency._STORES = stores[name]

    def instrument(module, name):
        original = module._rerank

        def rerank(entry, relatives, restricted):
            def counted(ids):
                counts[name].append(len(ids))
                return restricted(ids)
            return original(entry, relatives, counted)
        module._rerank = rerank

    with tempfile.TemporaryDirectory(prefix='rank-deps-') as tmp:
        with SessionDB(db_path=Path(tmp) / 'state.db') as db:
            ids = seed(db, args.size, random.Random(1))
            for name, module in modes.items():
                activate(name)
                start = time.thread_time_ns()
                for shape in SLICES:
                    read(db, **shape)
                cold[name] = (time.thread_time_ns() - start) / 1e6
                instrument(module, name)
            rng = random.Random(90)
            for i in range(args.rounds):
                sid = rng.choice(ids)
                stamp = 1_800_000_000 + i
                if i % 3 == 0:
                    db._execute_write(lambda c: c.execute('UPDATE sessions SET title = ? WHERE id = ?', (f'title{i}', sid)))
                elif i % 3 == 1:
                    db._execute_write(lambda c: c.execute('UPDATE sessions SET last_activity_at = ? WHERE id = ?', (stamp, sid)))
                else:
                    db._execute_write(lambda c: c.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'assistant', 'tick', ?)", (sid, stamp)))
                results = {}
                order = list(modes) if i % 2 else list(reversed(modes))
                for name in order:
                    activate(name)
                    start = time.thread_time_ns()
                    results[name] = [read(db, **shape) for shape in SLICES]
                    samples[name].append((time.thread_time_ns() - start) / 1e6)
                recency.ENABLED = False
                try:
                    exact = [read(db, **shape) for shape in SLICES]
                    assert results['baseline'] == results['dependencies'] == exact, i
                finally:
                    recency.ENABLED = True
            result = dict(size=args.size, rounds=args.rounds, parity_pages_per_mode=args.rounds * len(SLICES))
            for name, module in modes.items():
                result[name] = dict(cold_ms=cold[name], read_mean_ms=statistics.mean(samples[name]),
                    read_median_ms=statistics.median(samples[name]), total_including_cold_ms=cold[name] + sum(samples[name]),
                    ranked_candidates=sum(counts[name]), restricted_calls=len(counts[name]), outcomes=dict(module.OUTCOMES))
            result['net_cpu_ratio'] = result['dependencies']['total_including_cold_ms'] / result['baseline']['total_including_cold_ms']
            print(json.dumps(result, indent=2))
        for name in modes:
            activate(name)
            recency.clear()
    sys.modules['hermes_state_rank_memo'] = candidate


if __name__ == '__main__':
    main()
