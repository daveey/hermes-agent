"""Full-size projection through authenticated control, without cap changes."""
import asyncio

import pytest

from hermes_cli import code_attestation_snapshot as projection
from tests.gateway import test_code_provenance_opaque as helpers

ledger = helpers.ledger
runtime = helpers.runtime
opaque_runtime = helpers.opaque_runtime
pytestmark = pytest.mark.platforms('linux', 'macos')


def test_full_aggregate_refusal_preserves_previous_opaque_pages(opaque_runtime):
    runtime, cut = opaque_runtime
    a = runtime[2]
    cut['opaque'] = object()
    assert projection.MAX_SNAPSHOT_BYTES == 16 * 1024 * 1024
    assert projection.MAX_ENTRY_BYTES == 240 * 1024

    async def scenario():
        server, control, params = await helpers.helpers.start(runtime)
        try:
            # Real projection of retained execution metadata, not a builder stub.
            # Each row is within the entry limit; the combined sections are not.
            row = {'kind': 'pressure-fixture', 'filename': 'x' * 200000}
            a._units.extend(dict(row) for _ in range(80))
            first = await helpers.helpers.ask(runtime, params)
            assert first['ok'] and first['result']['complete'], first
            summary = first['result']
            assert 'opaque_module_provenance' in summary['incomplete']
            before = await helpers.helpers.ask(runtime, helpers.helpers.page_params(summary, section='metadata'))
            assert before['ok'], before
            snapshot = next(iter(control._snapshots.values()))['snapshot']
            assert snapshot.inventory.retained_opaque_bindings == 1
            assert sum(map(len, snapshot.sections['executed_units'])) > 16000000
            a._units.extend(dict(row) for _ in range(5))
            failed = await helpers.helpers.ask(runtime, params)
            assert failed['ok'] and not failed['result']['complete'], failed
            assert failed['result']['error'] == 'snapshot_too_large', failed
            assert 'snapshot_id' not in failed['result']
            assert len(control._snapshots) == 1
            assert next(iter(control._snapshots.values()))['snapshot'] is snapshot
            after = await helpers.helpers.ask(runtime, helpers.helpers.page_params(summary, section='metadata'))
            assert after['ok'], after
            for key in ('entries', 'sections', 'incomplete', 'captured', 'snapshot_id'):
                assert after['result'][key] == before['result'][key]
            # Projection failure is not an append failure: settled opaque history
            # and its raw blocking refusal survive without poisoning or clearing.
            assert a._opaque_state == 0
            assert 'opaque-module:1' in a._unknown & a._blocking_unknowns
        finally:
            await server.stop()
    asyncio.run(scenario())
