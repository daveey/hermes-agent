"""Deterministic Aurora breaker tests: no sockets, cooldown sleeps, or write replay."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora import _transport
from persistence.aurora._transport import AuroraTransport, _CircuitBreaker
from persistence.core.errors import (
    AuthorityRefusal,
    Conflict,
    PermanentStoreError,
    StoreUnavailable,
    TransientStoreError,
)


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    # Replace only this module's clock, not Python's process-wide time module.
    monkeypatch.setattr(_transport, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


@pytest.fixture
def client():
    client = Mock()
    client.request.side_effect = ControlPlaneError("unreachable")
    return client


def open_circuit(transport, client):
    before = client.request.call_count
    for _ in range(3):
        with pytest.raises(StoreUnavailable):
            transport.request("POST", "/test/write", body={"value": 1})
    assert client.request.call_count == before + 3


@pytest.mark.parametrize("status", [None, 408, 502, 503, 504])
def test_opens_after_three_connectivity_failures_and_fails_fast(clock, client, status):
    client.request.side_effect = ControlPlaneError("outage", status=status)
    transport = AuroraTransport(client)
    expected = StoreUnavailable if status is None else TransientStoreError
    for attempt in range(3):
        with pytest.raises(expected):
            transport.request("POST", "/test/write")
        assert client.request.call_count == attempt + 1
        assert bool(transport._circuit.open_until) is (attempt == 2)

    # Both reads and writes must fail without reaching the client or GET retry sleeps.
    for method in ("GET", "POST"):
        with pytest.raises(StoreUnavailable, match="circuit open") as caught:
            transport.request(method, "/test/write")
        assert caught.value.retry_after_ms == 2500
    clock.now += 2.0
    with pytest.raises(StoreUnavailable) as caught:
        transport.request("POST", "/test/write")
    assert caught.value.retry_after_ms == 500
    assert client.request.call_count == 3


def test_only_one_concurrent_half_open_probe_then_success_closes(clock, client):
    transport = AuroraTransport(client)
    open_circuit(transport, client)
    clock.now += 2.5
    entered, release = Event(), Event()

    def probe(*args, **kwargs):
        entered.set()
        assert release.wait(5), "test did not release the half-open probe"
        return {"ok": True}

    client.request.side_effect = probe
    with ThreadPoolExecutor(max_workers=5) as executor:
        future = executor.submit(transport.request, "POST", "/test/probe")
        try:
            assert entered.wait(5), "half-open probe did not reach the client"
            contenders = [
                executor.submit(transport.request, "POST", "/test/contender")
                for _ in range(4)
            ]
            for contender in contenders:
                with pytest.raises(StoreUnavailable, match="circuit open"):
                    contender.result(timeout=5)
            assert client.request.call_count == 4
        finally:
            release.set()
        assert future.result(timeout=5) == {"ok": True}

    assert transport._circuit.failures == 0
    assert transport._circuit.open_until == 0
    assert not transport._circuit.probing
    client.request.side_effect = None
    client.request.return_value = {"after": "recovery"}
    assert transport.request("POST", "/test/after") == {"after": "recovery"}
    assert client.request.call_count == 5


def test_failed_half_open_probe_reopens_for_full_cooldown(clock, client):
    transport = AuroraTransport(client)
    open_circuit(transport, client)
    generation = transport._circuit.generation
    clock.now += 2.5
    with pytest.raises(StoreUnavailable, match="unreachable"):
        transport.request("POST", "/test/probe")
    assert client.request.call_count == 4
    assert transport._circuit.generation == generation + 1
    assert not transport._circuit.probing
    clock.now += 2.0
    with pytest.raises(StoreUnavailable, match="circuit open") as caught:
        transport.request("POST", "/test/too-soon")
    assert caught.value.retry_after_ms == 500
    assert client.request.call_count == 4
    clock.now += 0.5
    client.request.side_effect = None
    client.request.return_value = {"ok": True}
    assert transport.request("POST", "/test/probe") == {"ok": True}
    assert transport._circuit.open_until == 0


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("phase", ["open", "probing", "recovered"])
def test_stale_ticket_cannot_change_newer_generation(clock, failed, phase):
    breaker = _CircuitBreaker()
    stale = breaker.enter()
    for _ in range(3):
        breaker.finish(breaker.enter(), failed=True)
    assert stale[0] != breaker.generation
    probe = None
    if phase != "open":
        clock.now += 2.5
        probe = breaker.enter()
        assert probe[1] is True
        if phase == "recovered":
            breaker.finish(probe, failed=False)
    before = (breaker.failures, breaker.generation, breaker.open_until, breaker.probing)
    breaker.finish(stale, failed=failed)
    assert (breaker.failures, breaker.generation, breaker.open_until, breaker.probing) == before
    if phase == "probing":
        assert probe is not None
        with pytest.raises(StoreUnavailable, match="circuit open"):
            breaker.enter()
        breaker.finish(probe, failed=False)
        assert breaker.enter()[1] is False


@pytest.mark.parametrize(
    "status, error",
    [(400, AuthorityRefusal), (401, AuthorityRefusal), (403, AuthorityRefusal),
     (404, None), (409, Conflict), (422, AuthorityRefusal),
     (429, TransientStoreError), (500, PermanentStoreError)],
)
@pytest.mark.parametrize("half_open", [False, True])
def test_reachable_refusals_reset_failures_and_close_probe(clock, client, status, error, half_open):
    transport = AuroraTransport(client)
    if half_open:
        open_circuit(transport, client)
        clock.now += 2.5
    else:
        for _ in range(2):
            with pytest.raises(StoreUnavailable):
                transport.request("POST", "/test/write")
    client.request.side_effect = ControlPlaneError("refused", status=status)
    if error is None:
        assert transport.request("POST", "/test/refusal") is None
    else:
        with pytest.raises(error):
            transport.request("POST", "/test/refusal")
    assert transport._circuit.failures == 0
    assert transport._circuit.open_until == 0
    assert not transport._circuit.probing
    # A new outage starts at one, rather than inheriting the previous failures.
    client.request.side_effect = ControlPlaneError("new outage")
    with pytest.raises(StoreUnavailable):
        transport.request("POST", "/test/write")
    assert transport._circuit.failures == 1
    assert transport._circuit.open_until == 0


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("status", [None, 408, 429, 502, 503, 504])
def test_writes_are_never_retried(clock, client, monkeypatch, method, status):
    sleep = Mock(side_effect=AssertionError("writes must not sleep/retry"))
    monkeypatch.setattr("persistence.core.read_budget.retry_sleep", sleep)
    client.request.side_effect = ControlPlaneError("reply lost", status=status)
    transport = AuroraTransport(client)
    expected = StoreUnavailable if status is None else TransientStoreError
    with pytest.raises(expected):
        transport.request(method, "/test/write", body={"value": 1})
    client.request.assert_called_once_with(method, "/test/write", query={}, body={"value": 1})
    sleep.assert_not_called()


def test_closed_transport_never_contacts_client_even_after_cooldown(clock, client):
    transport = AuroraTransport(client)
    open_circuit(transport, client)
    transport.close()
    clock.now += 10
    for method in ("GET", "POST"):
        with pytest.raises(StoreUnavailable, match="closed"):
            transport.request(method, "/test/write")
    assert client.request.call_count == 3
    assert not transport._circuit.probing


def test_cancelled_probe_releases_slot_and_reopens(clock, client):
    class Cancelled(BaseException):
        pass

    transport = AuroraTransport(client)
    open_circuit(transport, client)
    clock.now += 2.5
    client.request.side_effect = Cancelled()
    with pytest.raises(Cancelled):
        transport.request("POST", "/test/probe")
    assert not transport._circuit.probing
    with pytest.raises(StoreUnavailable, match="circuit open"):
        transport.request("POST", "/test/blocked")
    assert client.request.call_count == 4
    clock.now += 2.5
    client.request.side_effect = None
    client.request.return_value = {"ok": True}
    assert transport.request("POST", "/test/probe") == {"ok": True}
