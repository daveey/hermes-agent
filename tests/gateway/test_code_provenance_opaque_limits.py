"""Unchanged time budgets through real client I/O and capture/page consumers."""
import asyncio
import socket
import time
from types import SimpleNamespace

import pytest

from gateway import code_provenance_control as pc
from hermes_cli import code_provenance_client as client
from tests.gateway import test_code_provenance_opaque as opaque_helpers
from tests.gateway import test_code_provenance_control as helpers

ledger = helpers.ledger
runtime = helpers.runtime
opaque_runtime = opaque_helpers.opaque_runtime
pytestmark = pytest.mark.platforms('linux', 'macos')


def test_actual_default_client_timeout_on_silent_connected_peer(tmp_path, monkeypatch):
    from hermes_cli import gateway_runtime_discovery as discovery
    reader, silent = socket.socketpair()
    observed = []
    def connected(home, timeout):
        observed.append(timeout)
        return reader
    monkeypatch.setattr(discovery, 'connect_private', connected)
    before = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            client.query(tmp_path, {'schema': 1, 'op': 'capture'})
    finally:
        reader.close()
        silent.close()
    assert observed == [5]
    assert time.monotonic() - before >= 4.9


def test_real_opaque_snapshot_has_exact_thirty_second_expiry(opaque_runtime, monkeypatch):
    runtime, cut = opaque_runtime
    cut['opaque'] = object()
    async def scenario():
        server, control, params = await helpers.start(runtime)
        try:
            assert pc.CAPTURE_SECONDS == 2.0 and pc.TTL_SECONDS == 30.0
            first = await helpers.ask(runtime, params)
            assert first['result']['complete'], first
            stored = next(iter(control._snapshots.values()))
            clock = [100.0]
            # Scope clock to the control module, not the event loop/global time.
            monkeypatch.setattr(pc, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
            summary = control._publish('boundary-peer', stored['identity'], stored['snapshot'],
                                       stored['disk'], stored['ledger'])
            assert summary['ttl_seconds'] == 30.0
            assert control._snapshots['boundary-peer']['expires'] == 130.0
            clock[0] = 129.999
            page = control.handle(helpers.page_params(summary), 'boundary-peer')
            assert page['complete']
            assert 'opaque_module_provenance' in page['incomplete']
            clock[0] = 130.0
            assert control.handle(helpers.page_params(summary), 'boundary-peer') == pc._error('snapshot_expired')
            assert 'boundary-peer' not in control._snapshots
        finally:
            await server.stop()
    asyncio.run(scenario())
