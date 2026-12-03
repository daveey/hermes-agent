"""Runtime-only worker graph fault injection and canonical-runner evidence.

Run python scripts/worker_graph_mutants.py --out PATH. The pytest plugin swaps
compiled module objects in the test process only, never edits production source.
Failures at import/collection are harness errors, not kills. This is an audit
harness, not a persistence test that asserts source spelling.
"""
from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
import re
import subprocess
import sys

# name, module suffix, exact substitution (single occurrence), replacement.
MUTANTS = (
    ('five-attempt-budget', '', '_MAX_ATTEMPTS = 4', '_MAX_ATTEMPTS = 5'),
    ('retry-nonconflict', '', "exc.reason != 'revision_conflict'", 'False'),
    ('retry-spoofed-cause', '', 'not isinstance(cause, ControlPlaneError)', 'False'),
    ('retry-wrong-status', '', 'cause.status != 409', 'False'),
    ('ignore-envelope', '', "response.keys() != {'revisions', *DOMAINS}", 'False'),
    ('ignore-exhaustion', '', 'any(value == 2**63-1 for value in revisions.values())', 'False'),
    ('ignore-ack-shape', '', "ack.keys() != {'revisions'}", 'False'),
    ('ignore-ack-clocks', '', "clocks(ack['revisions']) != {domain: old+1 for domain, old in revisions.items()}", 'False'),
    ('double-encode-metadata', '', "json.dumps(row['value'])", "json.dumps(json.dumps(row['value']))"),
    ('wrong-row-order', '', 'ORDER BY rowid', 'ORDER BY rowid DESC'),
    ('no-close', '', 'conn.close()', 'None'),
    ('no-read-only', '', "conn.execute('PRAGMA query_only=ON')", 'None'),
    ('file-spill', '', "conn.execute('PRAGMA temp_store=MEMORY')", "conn.execute('PRAGMA temp_store=FILE')"),
    ('no-foreign-key', '', "conn.execute('PRAGMA foreign_keys=ON')", 'None'),
    ('no-sql-restrictions', '', 'conn.restricted = True', 'conn.restricted = False'),
    ('no-output-validation', '', 'return snapshots(result)', 'return result'),
    ('wrong-clock-keys', '_rows', 'value.keys() != set(DOMAINS)', 'False'),
    ('wrong-revision-type', '_rows', 'type(value) is not int', 'False'),
    ('wrong-revision-bounds', '_rows', 'not 0 <= value < 2**63', 'False'),
    ('ignore-nullability', '_rows', "return kind.endswith('?')", 'return True'),
    ('ignore-text-type', '_rows', 'not isinstance(value, str)', 'False'),
    ('ignore-nul', '_rows', "'\\x00' in value", 'False'),
    ('ignore-utf8', '_rows', "value.encode('utf-8')", 'None'),
    ('ignore-integer-type', '_rows', 'type(value) is int and', 'True and'),
    ('ignore-integer-bounds', '_rows', '-(2**63) <= value < 2**63', 'True'),
    ('ignore-float-type', '_rows', 'type(value) not in (int, float)', 'False'),
    ('ignore-finite-float', '_rows', 'return math.isfinite(value)', 'return True'),
    ('ignore-row-cap', '_rows', 'len(value) > table.cap', 'False'),
    ('ignore-row-keys', '_rows', 'row.keys() != table.columns.keys()', 'False'),
    ('ignore-composite-key', '_rows', 'if key in seen:', 'if False:'),
    ('ignore-empty-meta-key', '_rows', "not row['key']", 'False'),
    ('ignore-snapshot-domains', '_rows', 'value.keys() != set(DOMAINS)', 'False'),
    ('ignore-domain-tables', '_rows', 'value[domain].keys() != expected', 'False'),
    ('ignore-orphan-receipt', '_rows', "any(row['execution_id'] not in executions for row in value['workers']['receipts'])", 'False'),
    ('ignore-namespace-boundary', '_sql', "arg1 == 'coordination' and not _namespace_sql(sql, parameters)", 'False'),
    ('ignore-schema-boundary', '_sql', "arg1 == 'sqlite_master' and not _schema_sql(sql, parameters)", 'False'),
    ('allow-scripts', '_sql', 'if self.connection.restricted:', 'if False:'),
    ('allow-raw-cursor', '_sql', 'self.restricted and factory is not Cursor', 'False'),
    ('allow-foreign-database', '', "database not in (None, 'main')", 'False'),
    ('allow-unported-tables', '', 'arg1 not in _TABLE_NAMES and not schema_access', 'False'),
    ('allow-unsafe-functions', '', "arg2 in ('load_extension', 'writefile', 'readfile')", 'False'),
    ('ignore-sql-read-shape', '_sql', 'if re.fullmatch(', 'if False and re.fullmatch('),
    ('ignore-bound-namespace', '_sql', "params[0] == 'state_meta'", 'True'),
    ('ignore-create-boundary', '', 'action == sqlite3.SQLITE_CREATE_TABLE and arg1 not in _TABLE_NAMES', 'False'),
    ('double-unwrap-metadata', '', "row['value'] = json.loads(row['value'])", "row['value'] = json.loads(json.loads(row['value']))"),
)


def pytest_addoption(parser):
    parser.addoption('--graph-mutant', default=None)


def pytest_configure(config):
    selected = config.getoption('--graph-mutant')
    if selected is None:
        return
    name, suffix, old, new = next(m for m in MUTANTS if m[0] == selected)
    module = importlib.import_module('persistence.aurora._worker_graph'+suffix)
    source = Path(module.__file__).read_text(encoding='utf-8-sig')
    # Two identical envelope clauses live in separate functions in rows. Select
    # the first for snapshots, last for clocks, rather than silently changing both.
    if name == 'wrong-clock-keys':
        start = source.index('def clocks(')
        source = source[:start] + source[start:].replace(old, new, 1)
    else:
        assert old in source, name
        source = source.replace(old, new, 1)
    exec(compile(source, module.__file__, 'exec'), module.__dict__)
    graph = importlib.import_module('persistence.aurora._worker_graph')
    if suffix == '_rows':
        graph.clocks = module.clocks
        graph.snapshots = module.snapshots
    if suffix == '_sql':
        graph.Connection = module.Connection


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    files = ['tests/persistence/aurora/test_worker_graph'+s+'.py' for s in ('', '_closures', '_validation')]
    results = []
    for name, *_ in MUTANTS:
        command = ['/usr/bin/bash', 'scripts/run_tests.sh', *files, '--file-retries', '0', '-j', '3',
                   '--', '-p', 'scripts.worker_graph_mutants', '--graph-mutant', name, '-x']
        with (args.out / (name+'.log')).open('w') as output:
            result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT, timeout=90, check=False)
        text = (args.out / (name+'.log')).read_text(encoding='utf-8-sig')
        summary = re.findall(r'=== Summary: .*', text)
        harness_error = 'FAILED AT IMPORT/COLLECTION' in text or 'INTERNALERROR' in text or not summary
        killed = result.returncode != 0 and not harness_error and bool(re.search(r'[1-9][0-9]* failed', text))
        row = dict(name=name, exit_code=result.returncode, killed=killed, harness_error=harness_error, summary=summary)
        results.append(row)
        (args.out / 'manifest.json').write_text(json.dumps(results, indent=2)+'\n', encoding='utf-8')
        print(json.dumps(row), flush=True)
    return 0 if all(r['killed'] for r in results) else 1


if __name__ == '__main__':
    sys.exit(main())
