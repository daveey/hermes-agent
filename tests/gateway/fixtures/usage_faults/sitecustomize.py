"""Disposable fault: a rebound worker exits rc1 before its result publication.

Installed only by usage_restart_probe's missing_result variant. Never changes
installed source, invents a receipt or retries provider work.
"""
import importlib.abc
import importlib.machinery
from pathlib import Path
import runpy
import sys

runpy.run_path(str(Path(__file__).resolve().parents[1] / 'host_policy/sitecustomize.py'))
MODULE = 'gateway.capsule_contract'


def patch(module):
    original = module.worker_command

    def command(policy):
        argv = original(policy)
        assert argv == [sys.executable, '-m', 'agent.managed_worker'], argv
        return [sys.executable, str(Path(__file__).resolve().parents[1] / 'usage_fault_worker.py')]

    module.worker_command = command


class Loader(importlib.abc.Loader):
    def __init__(self, inner):
        self.inner = inner

    def create_module(self, spec):
        return self.inner.create_module(spec)

    def exec_module(self, module):
        self.inner.exec_module(module)
        patch(module)


class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name != MODULE:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is not None and spec.loader is not None:
            spec.loader = Loader(spec.loader)
        return spec


sys.meta_path.insert(0, Finder())
