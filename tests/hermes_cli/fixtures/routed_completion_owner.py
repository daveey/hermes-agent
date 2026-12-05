"""Disposable real gateway admission owner used by fresh-process custody tests."""
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

from gateway.config import GatewayConfig
from gateway.run import GatewayRunner
from gateway.session_authority import SessionAuthority, initialize_session_authority
from gateway.session_contract import SessionActor
from gateway.session_local import create_local_session
from hermes_cli.plugin_completions import RoutedCompletionRefusal, admit_routed_completion, read_routed_completion
from persistence_assembly import close_stores_under


async def main(home, phase, sid):
    # Admission proof only: leave the real committed FIFO queued; never run models.
    SessionAuthority._schedule = lambda self, ref: None
    runner = GatewayRunner(GatewayConfig(sessions_dir=home / 'sessions'))
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id=phase)
    runner._running = True
    runner._gateway_loop = asyncio.get_running_loop()
    runner._install_plugin_message_injector()
    try:
        if phase == 'prepare':
            actor = SessionActor('owner', str(home), frozenset({'session:create', 'session:submit'}), 'fixture')
            ref = create_local_session(authority, actor, dict(request_id='process-proof', source='cli',
                                                             model='fixture', toolsets=[]))
            authority.persistence.sessions.end(ref.session_id, 'cli_close')
            print(json.dumps({'session_id': ref.session_id}))
            return
        cold = sid not in authority.sessions
        args = dict(home=home, session_id=sid, producer_id='terminal-process-final', text='process result')
        if phase == 'outage':
            from contextlib import asynccontextmanager
            from gateway import session_authorities
            from hermes_cli.config_backend import ConfigBackendUnavailable

            @asynccontextmanager
            async def unavailable(_authority):
                raise ConfigBackendUnavailable('secret-sentinel')
                yield

            session_authorities.async_owner_scope = unavailable
            try:
                await asyncio.to_thread(admit_routed_completion, **dict(args, producer_id='outage-result'))
            except RoutedCompletionRefusal as exc:
                print(json.dumps({'reason': exc.reason, 'kind': exc.kind, 'loop_alive': True}))
                return
            raise AssertionError('configuration outage admitted input')
        operation = read_routed_completion if phase == 'read' else admit_routed_completion
        receipt = await asyncio.to_thread(operation, **args)
        assert receipt is not None
        rows = authority.persistence.admissions.list(session_id=sid, pending_only=False)
        print(json.dumps({'receipt': asdict(receipt), 'cold_before': cold, 'admissions': len(rows),
                          'viewers': sum(len(live.subscribers) for live in authority.sessions.values())}))
    finally:
        runner._running = False
        from hermes_cli.plugins import clear_published_gateway_message_host
        clear_published_gateway_message_host(runner)
        close_stores_under(home)


if __name__ == '__main__':
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else ''))
