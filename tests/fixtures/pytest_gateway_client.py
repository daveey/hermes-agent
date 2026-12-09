"""Explicit historical CLI oracle whose detached gateway is also a pytest oracle.

Only this named test entrypoint changes the child argv; ordinary CLI execution
keeps production Aurora selection and its enrollment refusal.
"""
import runpy
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from tests.fixtures.pytest_process import call_fixture


def main():
    module, *arguments = sys.argv[1:]
    sys.argv = [module, *arguments]

    def invoke():
        from hermes_cli import gateway_runtime_start

        def spawn(command, *args, **kwargs):
            if command[1:3] == ['-m', 'hermes_cli.main']:
                command = [*command[:2], 'tests.fixtures.pytest_module', *command[2:]]
            return subprocess.Popen(command, *args, **kwargs)

        peer = SimpleNamespace(**{**vars(subprocess), 'Popen': spawn})
        with patch.object(gateway_runtime_start, 'subprocess', peer):
            runpy.run_module(module, run_name='__main__', alter_sys=True)

    call_fixture(invoke)


if __name__ == '__main__':
    main()
