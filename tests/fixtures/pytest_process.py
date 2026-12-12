"""Run an explicit parity fixture inside a real, active pytest test.

These fixture programs exercise application code against the retained SQLite test
backend, not the production Aurora bootstrap. A plain Python child is deliberately
not a unit test merely because its parent is pytest. Keep that production boundary
intact: collect and execute the fixture's assertions as a pytest item in the child.
The caller owns its isolated home and cleanup; repository conftests must not replace
that home or install unrelated mocks in the fixture process.
"""
from contextvars import ContextVar
from pathlib import Path
import sys
from typing import Callable, TypeVar

T = TypeVar('T')
_ACTIVE_FIXTURE = ContextVar('active_child_fixture', default=False)


def call_fixture(callback: Callable[[], T]) -> T:
    """Return an explicit child oracle's value, raising on its pytest failure."""
    result: list[T] = []
    exits: list[SystemExit] = []
    def run():
        from tests.gateway.aurora_api_fixture import install
        from tests.fixtures.cron_sqlite import install_cron_sqlite
        from tests._fixtures.local_stores import install_metrics
        from tests._fixtures.kanban_sqlite import install as install_kanban
        import pytest
        with pytest.MonkeyPatch.context() as monkeypatch:
            install(monkeypatch)
            install_cron_sqlite(monkeypatch)
            install_metrics(monkeypatch)
            install_kanban(monkeypatch)
            try:
                result.append(callback())
            except SystemExit as exc:
                exits.append(exc)
    # Nested explicit helpers share the owning item, never an inherited env marker.
    if _ACTIVE_FIXTURE.get():
        run()
        status = 0
    else:
        status = run_fixture(run, terminal=False)
    if status != 0:
        raise AssertionError(f'Child unit oracle failed with pytest exit {status}')
    if exits:
        raise exits[0]
    return result[0]


def run_fixture(callback: Callable[[], None], *, terminal: bool = True) -> int:
    """Return pytest's exit status for one isolated fixture callback."""
    import pytest
    from tests._fixtures.persistence_backend import install
    install()

    def invoke():
        token = _ACTIVE_FIXTURE.set(True)
        try:
            # This entry point explicitly owns retained SQLite parity programs.
            # No repository conftest runs in the child (--noconftest).
            import persistence_assembly
            with pytest.MonkeyPatch.context() as monkeypatch:
                monkeypatch.setattr(persistence_assembly, "_test_default_provider", "sqlite")
                return callback()
        finally:
            _ACTIVE_FIXTURE.reset(token)

    class FixtureFile(pytest.File):
        def collect(self):
            yield pytest.Function.from_parent(self, name="fixture", callobj=invoke)

    class FixturePlugin:
        def pytest_collect_file(self, file_path, parent):
            if file_path == Path(__file__):
                return FixtureFile.from_parent(parent, path=file_path)
            return None

        def pytest_runtest_logreport(self, report):
            if not terminal and report.failed:
                print(report.longrepr, file=sys.stderr)

    return int(pytest.main([
        str(Path(__file__).resolve()), "--noconftest", "-s",
        "-o", "addopts=", "-o", "python_files=test_*.py",
        *(["-q"] if terminal else ["-p", "no:terminal"]),
    ], plugins=[FixturePlugin()]))
