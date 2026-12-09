"""Production routing refuses missing authority without opening local state."""
from pathlib import Path
import sqlite3

import pytest

from agent.class_routing import state


@pytest.mark.parametrize("existing", [False, True])
def test_missing_routing_authority_never_creates_or_opens_local_store(tmp_path, monkeypatch, existing):
    path = tmp_path / "custom" / "model-routing.sqlite3"
    if existing:
        path.parent.mkdir()
        path.write_bytes(b"retained legacy routing bytes")
    monkeypatch.setattr(state, "aurora_routing_config", lambda _: None)

    def forbidden(*args, **kwargs):
        pytest.fail("production routing attempted a local engine connection")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    with pytest.raises(state.RoutingStoreError, match="requires Aurora"):
        state.RoutingState(path)
    if existing:
        assert path.read_bytes() == b"retained legacy routing bytes"
    else:
        assert not path.parent.exists()


def test_selected_routing_failure_never_opens_local_store(tmp_path, monkeypatch):
    path = tmp_path / "model-routing.sqlite3"
    monkeypatch.setattr(state, "aurora_routing_config", lambda _: ("http://fixture", "", "scope"))

    def unavailable(*args, **kwargs):
        raise state.RoutingStoreError(0, "authority unavailable")

    monkeypatch.setattr(state, "_cp_post", unavailable)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: pytest.fail("local engine fallback"))
    routing = state.RoutingState(path)
    for operation in (lambda: routing.peek("session", "high"),
                      lambda: routing.allocate("session", None, "high", [], "v1", set())):
        with pytest.raises(state.RoutingStoreError, match="authority unavailable"):
            operation()
    assert not path.exists()
