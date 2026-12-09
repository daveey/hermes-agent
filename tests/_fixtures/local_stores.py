"""Opt-in local semantic oracles for portable project/metrics behavior suites."""
import pytest
import sys
from hermes_cli import projects_db
from hermes_cli.observability import shared_metrics
from tests._fixtures.projects_store import connect
from tests._fixtures.shared_metrics_store import SharedMetricsStore


@pytest.fixture
def local_projects(monkeypatch):
    monkeypatch.setattr(projects_db, "connect", lambda db_path=None: connect(db_path or projects_db.projects_db_path()))


@pytest.fixture
def local_metrics(monkeypatch):
    install_metrics(monkeypatch)


def install_metrics(monkeypatch):
    """Explicit opt-in for composed fixtures imported by other test modules."""
    original = shared_metrics.SharedMetricsStore
    for name, module in tuple(sys.modules.items()):
        if name.startswith("hermes_cli.observability") and getattr(module, "SharedMetricsStore", None) is original:
            monkeypatch.setattr(module, "SharedMetricsStore", SharedMetricsStore)
