"""The real parent sync round still owns transport, claims and park consumers."""
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_apply_worker as worker
from hermes_cli import kanban_wake_check as checks
from tests.hermes_cli import test_kanban_awaited_card_wake as helpers

kanban_home = helpers.kanban_home
svc = helpers.svc
live = helpers.live
probes = helpers.probes


def test_isolated_round_services_replica_completion_and_live_waiter(live, svc, kanban_home, probes):
    with worker.isolated_apply():
        owner, t0 = helpers._setup(live, svc, kanban_home, probes,
                                  f'hermes kanban wait-check task {helpers.REVIEW}')
        helpers._other(svc, helpers.REVIEW, {'status': 'done'})
        helpers._round(kanban_home, svc)
        assert sync.consume_dispatcher_wake()
        assert helpers._next_at(live, owner) <= t0 + 60
        checks.run_due_wake_checks(live, now=t0 + 60, wait=True)
        assert helpers._status(live, owner) == 'ready'
