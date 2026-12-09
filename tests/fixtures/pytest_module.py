"""Explicit historical module oracle with protocol-clean stdout.

Usage: python -m tests.fixtures.pytest_module acp_adapter.entry [arguments...]
The real module executes as an active pytest item; an ordinary production child
never gains a backend merely by inheriting its parent's environment.
"""
import runpy
import sys

from tests.fixtures.pytest_process import call_fixture


def main():
    module, *arguments = sys.argv[1:]
    sys.argv = [module, *arguments]
    def invoke():
        runpy.run_module(module, run_name='__main__', alter_sys=True)
    # The explicit owning test supplies its adapters; stdout stays protocol-clean.
    call_fixture(invoke)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
