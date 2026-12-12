"""Install consent observation must not acquire an interactive writer."""
from contextlib import contextmanager

import pytest

from cron.storage.config import PrimaryConfig
from hermes_cli.observability import shared_metrics as metrics
from hermes_cli.observability import shared_metrics_install_run as install
from hermes_cli.observability.metrics_store.aurora import Connection
from persistence.core.errors import StoreUnavailable


@pytest.mark.parametrize("present,unavailable,expected", [
    (True, False, True), (False, False, False), (False, True, False),
])
def test_install_consent_uses_one_readonly_request(tmp_path, monkeypatch, present, unavailable, expected):
    monkeypatch.setattr("hermes_cli.config.read_raw_config_readonly", lambda: {
        "telemetry": {"shared_metrics": {"enabled": True, "send": True}},
    })
    calls = []

    @contextmanager
    def connection(self):
        conn = Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-install-test"))

        def post(path, payload, **kwargs):
            calls.append((path, payload))
            assert path == "/exec", "consent observation must not retain an HTTP transaction"
            assert payload["read_only"] is True
            assert len(payload["statements"]) == 1
            assert payload["statements"][0]["params"] == [install._today_start()]
            if unavailable:
                raise StoreUnavailable("observation unavailable")
            return {"results": [{"columns": ["1"], "rows": [[1]] if present else [], "rowcount": -1}]}

        conn._post = post
        with conn:
            yield conn

    monkeypatch.setattr(metrics.SharedMetricsStore, "_ensure_schema", lambda self: None)
    monkeypatch.setattr(metrics.SharedMetricsStore, "_connection", connection)
    assert install.consented_day(tmp_path) is expected
    assert len(calls) == 1
