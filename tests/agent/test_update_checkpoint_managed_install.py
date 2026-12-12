"""Production install of the CP update-step owner in the managed worker: default-off, opt-in, human isolation."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import managed_worker as mw

IDENT = {'session_id': 's1', 'admission_id': 'a1', 'holder': 'h1', 'epoch': 3, 'generation': 2}
SPEC = {'identity': IDENT, 'original_request': {'text': 'hi'}, 'update_id': 'u1', 'dispatch_id': None}


def frame(**extra):
    return {'scope': {'session_id': 's1', 'epoch': 3, 'generation': 2}, **extra}


def policy(enabled):
    gateway = {'update_checkpoint': True} if enabled else {}
    return SimpleNamespace(config=lambda: {'gateway': gateway})


def install(agent, f, opted_in):
    with patch('hermes_cli.control_plane.ControlPlaneClient', MagicMock()), \
            patch('persistence.aurora.AuroraTransport', MagicMock()):
        return mw.install_update_checkpoint(agent, f, MagicMock(), policy(opted_in))


def test_no_spec_installs_nothing_and_leaves_agent_flag_unset():
    agent = SimpleNamespace()
    assert install(agent, frame(), True) is None
    assert not hasattr(agent, '_update_checkpoint_enabled')


def test_spec_without_explicit_opt_in_is_refused():
    agent = SimpleNamespace()
    with pytest.raises(ValueError, match='update_checkpoint_disabled'):
        install(agent, frame(update_checkpoint_v1=SPEC), False)
    assert not hasattr(agent, '_update_checkpoint_enabled')


def test_opt_in_installs_owner_and_enables_agent():
    agent = SimpleNamespace()
    checkpoint = install(agent, frame(update_checkpoint_v1=SPEC), True)
    assert checkpoint is not None and agent._update_checkpoint_enabled is True
    checkpoint.disable()
    assert agent._update_checkpoint_enabled is False and agent._update_pause_request is None


def test_install_resolves_profile_cp_file_without_exported_credentials(tmp_path, monkeypatch):
    from hermes_cli.control_plane import TOKEN_ENVS, URL_ENVS
    for key in (*TOKEN_ENVS, *URL_ENVS):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    (tmp_path / 'aurora-cp.env').write_text(
        'HERMES_AURORA_CP_URL=http://127.0.0.1:18765\n'
        'HERMES_AURORA_CP_TOKEN=fixture-only\n')
    checkpoint = mw.install_update_checkpoint(
        SimpleNamespace(), frame(update_checkpoint_v1=SPEC), MagicMock(), policy(True))
    transport = checkpoint.owner.transport
    client = transport._get_client()
    assert client.base_url == 'http://127.0.0.1:18765'
    transport.close()


def test_scope_mismatch_is_refused():
    bad = {**SPEC, 'identity': {**IDENT, 'generation': 9}}
    with pytest.raises(ValueError, match='update_checkpoint_scope_mismatch'):
        install(SimpleNamespace(), frame(update_checkpoint_v1=bad), True)


def controls(agent):
    with patch.object(mw.WorkerControls, 'read', lambda self: None):  # no reader thread against a mock pipe
        c = mw.WorkerControls(MagicMock(), 'route', stream=MagicMock())
    c.agent = agent
    return c


def test_pending_human_prompts_hold_the_original_loop_until_all_settle():
    agent = SimpleNamespace()
    c = controls(agent)
    c._human_pending('p1')
    c._human_pending('p2')
    assert agent._update_human_pending is True
    c._human_settled('p1')
    assert agent._update_human_pending is True  # p2 still pending
    c._human_settled('p2')
    assert agent._update_human_pending is False


@pytest.mark.parametrize('failure', [None, ValueError('bad spec'), OSError('CP unavailable'), RuntimeError('CP unavailable')])
def test_pause_failure_keeps_reader_and_turn_alive(failure):
    agent = SimpleNamespace()
    c = controls(agent)
    c.policy, c.bootstrap = policy(failure is not None), frame()
    # A finish after pause proves the reader survived without an EOF shutdown.
    frames = iter([{'type': 'update.pause', 'spec': SPEC}, {'type': 'finish'}])
    with patch.object(mw, 'read_frame', side_effect=lambda stream: next(frames)), \
            patch.object(mw, 'install_update_checkpoint', side_effect=failure) as installer, \
            patch.object(c, 'stop') as stop:
        c.read()
    assert c.finish.is_set()
    stop.assert_not_called()
    if failure is None:
        installer.assert_not_called()
    else:
        assert c.checkpoint_disabled
        assert agent._update_checkpoint_enabled is False


@pytest.mark.parametrize('failure', [OSError('CP unavailable'), RuntimeError('CP unavailable')])
def test_arm_failure_keeps_reader_and_turn_alive(failure):
    agent = SimpleNamespace(_update_checkpoint_enabled=True)
    c = controls(agent)
    c.policy, c.bootstrap = policy(True), frame()
    c.checkpoint = MagicMock()
    c.checkpoint.pause.side_effect = failure
    frames = iter([{'type': 'update.pause', 'spec': SPEC}, {'type': 'finish'}])
    with patch.object(mw, 'read_frame', side_effect=lambda stream: next(frames)), patch.object(c, 'stop') as stop:
        c.read()
    stop.assert_not_called()
    c.checkpoint.disable.assert_called_once()
    assert c.finish.is_set() and c.checkpoint_disabled
    assert agent._update_checkpoint_enabled is False


def test_cut_does_not_checkpoint_while_a_human_prompt_is_pending():
    from agent.update_checkpoint import cut
    agent = SimpleNamespace(_update_checkpoint_enabled=True, _update_pause_request=SimpleNamespace(task_id='t'),
                            _update_human_pending=True)
    with patch.object(cut, 'capture', side_effect=AssertionError('must not capture')):
        cut.checkpoint_after_tool(agent, SimpleNamespace(effective_task_id='t'))


def test_original_turn_with_opt_out_or_bad_spec_runs_without_checkpoint():
    for opted_in, spec in ((False, SPEC), (True, {**SPEC, 'identity': {**IDENT, 'generation': 9}})):
        c = controls(SimpleNamespace())
        c.bootstrap, c.policy = frame(update_checkpoint_v1=spec), policy(opted_in)
        with patch('hermes_cli.control_plane.ControlPlaneClient', MagicMock()), \
                patch('persistence.aurora.AuroraTransport', MagicMock()):
            c.install_bootstrap_checkpoint(c.bootstrap)
        assert c.checkpoint is None and c.checkpoint_disabled is True


def test_replacement_turn_with_bad_install_fails_closed():
    c = controls(SimpleNamespace())
    c.policy = policy(False)
    with pytest.raises(ValueError, match='update_checkpoint_disabled'):
        c.install_bootstrap_checkpoint(frame(update_checkpoint_v1={**SPEC, 'dispatch_id': 'd1'}))


def test_disable_racing_the_bootstrap_install_disables_the_new_checkpoint():
    c = controls(SimpleNamespace())
    c.policy = policy(True)
    c.checkpoint_disabled = True  # update.disable arrived before the install finished
    with patch('hermes_cli.control_plane.ControlPlaneClient', MagicMock()), \
            patch('persistence.aurora.AuroraTransport', MagicMock()):
        c.install_bootstrap_checkpoint(frame(update_checkpoint_v1=SPEC))
    assert c.checkpoint is not None and c.checkpoint.enabled is False
