"""Update completion and dashboard restart bookkeeping."""
from types import SimpleNamespace

import pytest

from hermes_cli import update_cmd, update_cmd_maint


@pytest.mark.parametrize("message, success", [
    ("✓ Update complete!", True),
    ("✓ Already up to date!", True),
    ("⚠ Local changes were parked", False),
])
@pytest.mark.parametrize("action_id", ["a" * 32, "invalid"])
def test_completion_reports_message_and_action_receipt(monkeypatch, capsys, message, success, action_id):
    monkeypatch.setattr(update_cmd, "_post_update_sqlite_runtime_status",
                        lambda: pytest.fail("an Aurora update probed the interpreter's SQLite"))
    monkeypatch.setattr(update_cmd, "_branch_head_suffix", lambda: "")
    monkeypatch.setenv("HERMES_ACTION_ID", action_id)

    assert update_cmd_maint._print_verified_update_completion(message) is success

    expected = [message]
    if action_id != "invalid":
        expected.append(f"=== hermes-update completed {action_id} ===")
    assert capsys.readouterr().out.splitlines() == expected


@pytest.mark.parametrize('already_restarted_units', [None, {'hermes-serve'}])
def test_dashboard_refresh_preserves_restart_bookkeeping(already_restarted_units, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(update_cmd, '_m', lambda: SimpleNamespace(
        _kill_stale_dashboard_processes=lambda **kwargs: calls.append(kwargs) or {'unrecovered': [1234]}))
    update_cmd_maint._refresh_dashboard_after_update(already_restarted_units=already_restarted_units)
    from hermes_constants import get_hermes_home
    assert calls == [{'restart_managed': True, 'already_restarted_units': already_restarted_units,
                      'scope_home': str(get_hermes_home())}]
    assert 'could not be auto-restarted' in capsys.readouterr().out
