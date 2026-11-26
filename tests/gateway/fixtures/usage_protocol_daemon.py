"""Opt in the frozen native policy BEFORE reservation; not production activation."""
from dataclasses import replace
import json
import runpy

from gateway import session_kanban

build_policy = session_kanban.build_kanban_policy


def staged_policy(*args, **kwargs):
    policy, private = build_policy(*args, **kwargs)
    context = dict(json.loads(policy.kanban_json), usage_protocol=2)
    return replace(policy, kanban_json=json.dumps(context)), private


session_kanban.build_kanban_policy = staged_policy
runpy.run_module('gateway.run', run_name='__main__')
