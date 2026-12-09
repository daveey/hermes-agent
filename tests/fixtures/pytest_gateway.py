"""Historical gateway lifecycle oracle, never a production entrypoint."""
import asyncio
import os
import sys

from tests.fixtures.pytest_process import call_fixture


def main():
    from gateway.run import start_gateway
    def boot():
        import pytest
        from tests.fixtures.cron_sqlite import install_cron_sqlite
        from tests._fixtures.local_stores import install_metrics
        from tests.gateway.durable_api_fixture import install as install_api_documents
        with pytest.MonkeyPatch.context() as monkeypatch:
            install_cron_sqlite(monkeypatch)
            install_metrics(monkeypatch)
            install_api_documents(monkeypatch)
            return asyncio.run(start_gateway())
    success = call_fixture(boot)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0 if success else 1)


if __name__ == '__main__':
    main()
