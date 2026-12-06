"""Actual public routing regressions, behavioral RED on the run3 checkpoint.

Expected keys were observed from disposable bundled SQLite3.53.1, NOT guessed.
These nominal cases are now GREEN. Boundary/depth and complete constructor
acceptance remain separate gates; this file is not whole-primary acceptance.
"""
import pytest
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
from tests.persistence.aurora import test_cp_routing as routing

isolated_cp = routing.isolated_cp
owned_graph = routing.owned_graph
cp = routing.cp


@pytest.mark.parametrize('raw,expected', [
    ('{"session_id": 8.024906226917024e-139}', '8.0249062269170239e-139'),
    ('{"session_id": 1726165109.7989244}', '1726165109.7989245'),
    ('{"session_id": 8100235.881696925}', '8100235.8816969246'),
])
def test_numeric_retirement_fence_parity(cp, raw, expected):
    cp.snapshot['authority']['receipts'] = [{'key': RETIRED_PREFIX+expected, 'value':'{}'}]
    assert cp.routing.route_retired('route', raw)
    cp.routing.upsert_routing_entry('route', raw)
    assert cp.routing.load_routing_entries() == {}


def test_json5_extraction_supported_by_old_json1(cp):
    raw = "{'session_id':'s'}"
    cp.routing.upsert_routing_entry('route', raw)
    assert cp.routing.load_routing_entries() == {'route':raw}
