"""Slow feed pages must yield to sibling boards without certifying an incomplete pull."""
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_backlog as backlog
from hermes_cli import kanban_sync_client as ksc
from tests.hermes_cli import kanban_sync_support as support
from tests.hermes_cli import test_kanban_sync_push_starvation as fixtures

kanban_home = fixtures.kanban_home
svc = fixtures.svc
live = fixtures.live
_fresh_loop_state = fixtures._fresh_loop_state


@pytest.mark.parametrize("max_pages,pages,elapsed,expected", [
    (20, 0, 30, False), (20, 1, 4.9, False), (20, 1, 5, True),
    (2, 2, 0, True), (None, 100, 1000, False), (0, 0, 0, True),
])
def test_pull_budget_boundaries(monkeypatch, max_pages, pages, elapsed, expected):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(backlog, "_pull_clock", lambda: clock.now)
    budget = backlog.PullBudget(max_pages)
    clock.now += elapsed
    assert budget.exhausted(pages) == expected



class SlowHub(fixtures.PagedHub):
    def __init__(self, svc, clock):
        super().__init__(svc, fixtures.ME, [])
        self.clock = clock

    def changes(self, board, since, limit=500):
        page = super().changes(board, since, limit)
        self.clock.now += 30
        return page


@pytest.mark.parametrize("max_pages,expected", [(20, 1), (None, 3), (0, 0)])
def test_slow_pages_yield_only_bounded_pulls(live, svc, kanban_home, monkeypatch, max_pages, expected):
    fixtures._other_creates(svc, 3)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(backlog, "_pull_clock", lambda: clock.now, raising=False)
    hub = SlowHub(svc, clock)
    with ksc.open_shadow(fixtures.BOARD, fixtures.ME) as replica:
        pulled = ksc.pull(replica, hub, fixtures.BOARD, observers=False, max_pages=max_pages)
        assert int(pulled) == expected
        assert pulled.more == (max_pages is not None)
        assert sync.sync_state(replica)["cursor"] == expected
        assert replica.execute("SELECT count(*) FROM tasks").fetchone()[0] == expected


def test_slow_board_yields_to_sibling_then_resumes_to_head(live, svc, kanban_home, monkeypatch):
    fixtures._other_creates(svc, 3)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(backlog, "_pull_clock", lambda: clock.now, raising=False)
    sibling = kanban_home / "sibling.db"
    with kbc.connect_closing(sibling) as conn:
        ksc.ensure_identity(conn, "bb", fixtures.ME)
        sync.set_mode(conn, "shadow")
    support.write_sync_config(kanban_home, True)
    hub = SlowHub(svc, clock)
    boards = [(fixtures.BOARD, kanban_home / "kanban.db"), ("bb", sibling)]
    results = ksc.sync_all_once(hub, boards=boards)
    assert all(r.error is None for r in results)
    assert results[0].behind and results[0].pulled == 1
    cursor, stamp = fixtures._replica_state()
    assert cursor == 1 and stamp is None
    with ksc.open_shadow("bb", fixtures.ME) as replica:
        assert replica.execute("SELECT pulled_at FROM kanban_sync_state").fetchone()[0] is not None
    assert backlog.due(boards) == [boards[0]]
    for _ in range(3):
        result = ksc.sync_board(fixtures.BOARD, boards[0][1], hub, fixtures.ME)
        if not result.behind:
            break
    assert not result.behind
    cursor, stamp = fixtures._replica_state()
    assert cursor == svc.board(fixtures.BOARD)["seq"] and stamp is not None
    assert backlog.due(boards) == []
