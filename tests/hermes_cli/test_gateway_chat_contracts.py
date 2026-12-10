"""Gateway chat behavior contracts."""

from dataclasses import asdict
import pytest
from tests.gateway.test_cli_plugin_command_in_gateway import _Wire
from tests.gateway.test_plugin_keyless_inject import keyless_gateway, landed_once, noted
from types import SimpleNamespace
from unittest.mock import AsyncMock


# A resumed classic CLI shows what each pending admission will run, safely, from the real snapshot.
def test_resume_lists_pending_admission_text_capped_and_terminal_safe(capsys):
    from gateway.session_authority import SessionAuthority
    from hermes_cli.gateway_chat_view import GatewayChatView

    authority = object.__new__(SessionAuthority)
    authority.profile_id, authority.epoch = "profile", 3
    authority.launch_sources = {"stored": "cli"}  # the resumed classic CLI's launch source
    row = {"target_session_id": "stored", "outcome": None, "owner_epoch": 3}
    hostile = "\x1b]0;pwned\x07\x1b[2Jdeploy\rhidden\x08\u202e\x9b31m now " + "x" * 200
    rows = [
        {**row, "admission_id": "adm-unknown", "seq": 1, "status": "unknown", "generation": 4,
         "request_id": "in-1", "payload": {"native_text_v1": {"event": {"text": "summarise the logs"}}}},
        {**row, "admission_id": "adm-queued", "seq": 2, "status": "queued", "generation": None,
         "request_id": "in-2", "payload": {"text": hostile}},
    ]
    # The authority's own snapshot projection, exactly what session.resume ships to the CLI.
    snapshot = {"stored_session_id": "stored",
                "pending": [asdict(authority._pending_receipt(r)) for r in rows]}

    GatewayChatView(None, snapshot).show_pending()

    err = capsys.readouterr().err
    lines = err.splitlines()
    assert lines.index('    "summarise the logs"') < lines.index("/discard adm-unknown")
    queued = next(line for line in lines if "deploy hidden" in line)
    assert "now xxx" in queued
    assert queued.startswith('    "') and queued.endswith('…"')
    assert len(queued[5:-1]) <= 80
    assert not [ch for ch in err if ch != "\n" and not ch.isprintable()], repr(err)


# `ctx.inject_message(text)` with no session_key/origin (plugins.md "Active CLI conversation") reaches
# the attached classic `hermes chat` session as a queued prompt, from a plugin's own thread (B2-11).
#
# The classic CLI loads no plugin code on a gateway session (PLG-7): the plugin runs in the gateway, which
# picks the one attached classic CLI session of the plugin's profile.
@pytest.mark.platforms("linux")
def test_no_key_inject_submits_into_the_attached_classic_session(tmp_path):
    with keyless_gateway(tmp_path) as (desc, home, work, log, peer):
        wire = _Wire(home, desc)
        try:
            sid = wire.call('session.create', request_id='b2-11', source='cli', toolsets=[], cwd=str(work))['session_id']
            wire.call('slash.exec', session_id=sid, command='/inj-thread New data arrived')
            accepted = noted(log, 'thread', 'New data arrived')
            target = landed_once(home, peer, 'New data arrived')
        finally:
            wire.close()
    assert accepted is True
    assert target == sid


@pytest.mark.asyncio
async def test_the_classic_chat_view_reads_no_plugin_manager(monkeypatch):
    """No plugin code runs in the classic CLI process on a gateway session, so its chat view has no
    plugin inject slot to install."""
    import asyncio
    import hermes_cli.plugins as plugins_mod
    from hermes_cli.gateway_chat_view import GatewayChatView
    monkeypatch.setattr(plugins_mod, 'get_plugin_manager', lambda: pytest.fail('the chat view read the plugin manager'))

    class Peer:
        events = asyncio.Queue()

        async def rpc(self, method, **params):
            return {}

    async def read_line(prompt, symbol):
        return '/quit'

    view = GatewayChatView(Peer(), {'stored_session_id': 'sid'})
    view._read_line = read_line
    assert await view.run() == 0


# The classic CLI view submits a ``send`` directive from slash.exec as its own durable turn.
@pytest.mark.asyncio
async def test_send_directive_prints_notice_and_submits_through_the_view(capsys):
    from hermes_cli.gateway_chat_commands import run_command
    reply = {'type': 'send', 'message': 'PLAN PROMPT BODY', 'display': '/plan add a cache',
             'notice': 'Planning: add a cache'}
    view = SimpleNamespace(client=SimpleNamespace(rpc=AsyncMock(return_value=reply)), session_id='s',
                           submit=AsyncMock())
    await run_command(view, '/plan', 'add a cache')
    assert view.client.rpc.await_args.kwargs == {'session_id': 's', 'command': 'plan add a cache'}
    view.submit.assert_awaited_once_with('PLAN PROMPT BODY')
    printed = capsys.readouterr().out
    assert 'Planning: add a cache' in printed and '● /plan add a cache' in printed
    assert 'PLAN PROMPT BODY' not in printed  # model-facing body is never painted


@pytest.mark.asyncio
async def test_exec_output_still_prints(capsys):
    from hermes_cli.gateway_chat_commands import run_command
    view = SimpleNamespace(client=SimpleNamespace(rpc=AsyncMock(return_value={'type': 'exec', 'output': 'curator ok'})),
                           session_id='s', submit=AsyncMock())
    await run_command(view, '/curator', '')
    assert 'curator ok' in capsys.readouterr().out and not view.submit.called
