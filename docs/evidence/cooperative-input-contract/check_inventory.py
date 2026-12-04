#!/usr/bin/env python3
"""Read immutable Git source; verify original and supplemental inventories."""
import ast
import hashlib
import json
import subprocess
from pathlib import Path
root = Path(__file__).resolve().parents[3]
old = json.loads((root / 'docs/cooperative-update-source-inventory.json').read_text())
count = 0
for item in old['files']:
    data = subprocess.check_output(['git', 'show', old['source_sha'] + ':' + item['path']], cwd=root, timeout=30)
    assert len(data) == item['bytes'], item['path']
    assert hashlib.sha256(data).hexdigest() == item['sha256'], item['path']
    count += 1
print(f"ORIGINAL INVENTORY: {count} files; 0 mismatches; immutable source {old['source_sha']}")
paths = ['agent/interrupt_control.py', 'agent/agent_runtime_helpers.py', 'agent/turn_finalizer.py', 'gateway/session_pending_controls.py', 'gateway/session_authority.py', 'gateway/session_busy_controls.py', 'gateway/session_queued_controls.py']
files = []
for path in paths:
    data = subprocess.check_output(['git', 'show', old['source_sha'] + ':' + path], cwd=root, timeout=30)
    wanted = {'interrupt', 'steer', 'redirect', '_drain_pending_redirect', '_drain_pending_steer', '_drain_leftover_steer', 'withdraw_steer', 'apply_pending_steer_to_tool_results', 'respond', 'correct', 'steer_queued', '_deliver', 'steer_agent', 'adopt_agent'}
    symbols = [{'name': n.name, 'line': n.lineno, 'end_line': n.end_lineno, 'kind': type(n).__name__} for n in ast.walk(ast.parse(data)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name in wanted]
    files.append({'path': path, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'immutable_url': 'https://github.com/softmax-universe/daveey-hermes/blob/' + old['source_sha'] + '/' + path, 'symbols': symbols})
result = {'schema': 'cooperative_source_inventory_v1', 'scope': 'source_only_not_loaded_closure_or_runtime_proof', 'repository': old['repository'], 'branch': old['branch'], 'source_sha': old['source_sha'], 'supplements': 'docs/cooperative-update-source-inventory.json', 'files': files}
print('SUPPLEMENT_JSON=' + json.dumps(result, indent=2))
