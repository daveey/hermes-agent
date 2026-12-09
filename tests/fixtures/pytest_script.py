"""Run an explicit historical script oracle as an active pytest item.

Usage: python -m tests.fixtures.pytest_script -c CODE [arguments...]
   or: python -m tests.fixtures.pytest_script PATH [arguments...]
Only this test entrypoint opts in; ordinary Python children stay Aurora-only.
"""
import runpy
import sys
from pathlib import Path

from tests.fixtures.pytest_process import call_fixture


def main():
    target, *arguments = sys.argv[1:]
    if target == '-c':
        source, *arguments = arguments
        sys.argv = ['-c', *arguments]
        def invoke():
            exec(compile(source, '<string>', 'exec'), {'__name__': '__main__'})
    else:
        sys.argv = [target, *arguments]
        def invoke():
            # Match direct Python script invocation, including sibling imports.
            sys.path.insert(0, str(Path(target).resolve().parent))
            runpy.run_path(target, run_name='__main__')
    call_fixture(invoke)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
