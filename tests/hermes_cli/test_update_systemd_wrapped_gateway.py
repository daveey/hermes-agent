"""An updater must not steal a credential-wrapped systemd gateway's lock."""

from types import SimpleNamespace

import pytest

from hermes_cli import gateway
from hermes_cli import update_cmd_fleet as fleet
from hermes_cli import update_cmd_posix_pause as pause


@pytest.fixture
def wrapped_service(monkeypatch):
    """Use the real pre-swap ownership proof, not an inherited supervisor marker."""
    monkeypatch.setattr(gateway, "is_linux", lambda: True)
    monkeypatch.setattr(pause, "_pid_cgroup", lambda pid: (
        "/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service"
    ))
    monkeypatch.setattr(pause, "_ppid", lambda pid: 4100)
    monkeypatch.setattr(fleet, "_unit_main_pid", lambda cmd, unit: 4100)
    monkeypatch.setattr(fleet, "_systemctl", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout="always\n"
    ))
    monkeypatch.setattr(gateway, "_capture_gateway_argv", lambda pid: [
        "python", "-m", "hermes_cli.main", "gateway", "run"
    ])
    launches = []
    monkeypatch.setattr(gateway, "launch_detached_profile_gateway_restart", lambda *args: (
        launches.append(args) or True
    ))
    monkeypatch.setattr(gateway, "launch_detached_gateway_restart_by_cmdline", lambda *args: (
        pytest.fail("must not arm an argv restart watcher")
    ))
    return launches


@pytest.mark.parametrize("main_pid", [4100, 4200])
def test_update_returns_wrapped_or_direct_gateway_to_systemd(monkeypatch, wrapped_service, main_pid):
    monkeypatch.setattr(fleet, "_unit_main_pid", lambda cmd, unit: main_pid)
    assert gateway._prepare_profile_gateway_update_restart("default", 4200) == "external-supervisor"
    assert wrapped_service == []


@pytest.mark.parametrize("missing_proof", ["foreign-main", "no-restart", "unknown-cgroup", "scope"])
def test_systemd_context_alone_does_not_claim_gateway(monkeypatch, wrapped_service, missing_proof):
    if missing_proof == "foreign-main":
        monkeypatch.setattr(fleet, "_unit_main_pid", lambda cmd, unit: 4000)
    elif missing_proof == "no-restart":
        monkeypatch.setattr(fleet, "_systemctl", lambda *args, **kwargs: SimpleNamespace(stdout="no\n"))
    elif missing_proof == "unknown-cgroup":
        monkeypatch.setattr(pause, "_pid_cgroup", lambda pid: None)
    else:
        monkeypatch.setattr(pause, "_pid_cgroup", lambda pid: "/user.slice/session-1.scope")
    assert gateway._prepare_profile_gateway_update_restart("default", 4200) == "detached"
    assert wrapped_service == [("default", 4200)]


def test_manual_sweep_hands_wrapped_gateway_back_without_watcher(monkeypatch, wrapped_service):
    """Compose the actual failing late sweep with its MainPID-only inventory."""
    monkeypatch.setattr(gateway, "_get_service_pids", lambda **kwargs: {4100})
    monkeypatch.setattr(pause, "already_restarted", lambda: {"pids": set()})
    monkeypatch.setattr(gateway, "find_gateway_pids", lambda **kwargs: [4200])
    monkeypatch.setattr(gateway, "find_profile_gateway_processes", lambda **kwargs: [
        SimpleNamespace(pid=4200, profile="default")
    ])
    monkeypatch.setattr(fleet, "_scoped_manual_gateway_pids", lambda pids, **kwargs: pids)
    monkeypatch.setattr(fleet, "_signalled_identity", lambda pid: 123)
    drained = []
    monkeypatch.setattr(fleet, "_drain_or_signal_gateway_for_update", lambda pid, *args, **kwargs: (
        drained.append(pid) or True
    ))
    monkeypatch.setattr(gateway, "_wait_for_gateway_exit", lambda **kwargs: True)
    out = fleet._GatewayRestartOutcome(
        incomplete=False, phase_errors=[], pre_restart_gateway_pids=[4200],
        restarted_services=[], failed_or_stale_units=[], relaunched_profiles=[],
        externally_supervised_profiles=[], killed_pids=set(),
    )
    fleet._restart_manual_gateways(out, 30)
    assert drained == [4200]
    assert out.externally_supervised_profiles == ["default"]
    assert out.relaunched_profiles == []
    assert wrapped_service == []
