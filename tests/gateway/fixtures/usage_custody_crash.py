"""SIGKILL at native replica rebuild, only against a parent-created fixture DB. [daveey]"""
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from hermes_cli import kanban_sync_client as client


def main():
    if sys.argv[1] == '--mirror-crash':
        return mirror_crash(Path(sys.argv[2]), Path(sys.argv[3]))
    path = Path(sys.argv[1])
    if not path.is_file():
        raise ValueError('fixture database required')
    client.shadow_path = lambda slug: path
    def expired(*args, **kwargs):
        raise client.Resync('fixture retention floor')
    client.pull = expired
    original = client.open_shadow
    calls = 0
    def open_shadow(slug, gateway):
        nonlocal calls
        calls += 1
        if calls == 2:
            # Real _pulled_replica has fsynced, closed and unlinked the old DB.
            if path.exists() or not path.with_suffix('.usage-custody.json').is_file():
                raise AssertionError('native rebuild boundary not reached')
            os.kill(os.getpid(), signal.SIGKILL)
        return original(slug, gateway)
    client.open_shadow = open_shadow
    with client._pulled_replica('default', object(), 'receiver'):
        raise AssertionError('fixture should die before replacement opens')


def mirror_crash(path, live_path):
    from dataclasses import replace
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli import kanban_usage_custody as custody
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_worker_node import _changes_for
    if not path.is_file() or not live_path.is_file():
        raise ValueError('parent-created fixture databases required')
    with connect_closing(path) as source, connect_closing(live_path) as live:
        sync.install_or_remove(source, str(path))
        sync.install_or_remove(live, str(live_path))
        card = source.execute('SELECT * FROM tasks LIMIT 1').fetchone()
        summary = [c for c in _changes_for(source, card['id'], card) if c.fields.get('kind') == 'worker_result'][-1]
        def die(source):
            assert live.in_transaction and not source.in_transaction
            os.kill(os.getpid(), signal.SIGKILL)
        custody.mirror = die
        with custody.mirroring(live):
            sync.apply_remote_changes(source, [replace(summary, origin_gateway='conflicting-fixture-source')], new_cursor=12345, observers=False)


if __name__ == '__main__':
    main()
