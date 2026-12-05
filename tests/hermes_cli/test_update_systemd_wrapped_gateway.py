"""An updater must not steal a credential-wrapped systemd gateway's lock."""

import os
import subprocess
import sys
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
    monkeypatch.setattr(fleet, "_systemctl", lambda cmd, **kwargs: SimpleNamespace(
        returncode=0, stdout="always\n" if "--property=Restart" in cmd else ""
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


@pytest.mark.parametrize("policy", ["always", "on-failure", "on-abnormal", "on-abort", "on-watchdog", "on-success", "no", "unknown", ""])
def test_handback_requires_restart_after_update_exit(monkeypatch, wrapped_service, policy):
    monkeypatch.setattr(fleet, "_systemctl", lambda cmd, **kw: SimpleNamespace(
        returncode=0, stdout=policy if "--property=Restart" in cmd else ""))
    expected = "external-supervisor" if policy in {"always", "on-failure"} else "supervisor-unproven"
    assert gateway._prepare_profile_gateway_update_restart("default", 4200) == expected
    assert wrapped_service == []
    # Pre-swap kill protection is distinct: abnormal-exit policies still respawn
    # on the forced termination used there, so retain that existing classification.
    assert pause._respawning_service(4200) == ("hermes-gateway.service" if policy not in {"", "no"} else None)


@pytest.mark.parametrize("policy,prop,status,rc,proven", [
    ("always", "RestartPreventExitStatus", "75", 0, False),
    ("always", "RestartPreventExitStatus", "78", 0, True),
    ("always", "SuccessExitStatus", "75", 0, True),
    ("on-failure", "SuccessExitStatus", "75", 0, False),
    ("on-failure", "SuccessExitStatus", "0", 0, True),
    ("always", "RestartPreventExitStatus", "", 1, False),
    ("always", "SuccessExitStatus", "", 1, False),
    ("always", "RestartPreventExitStatus", "TEMPFAIL", 0, False),
    ("always", "SuccessExitStatus", "TEMPFAIL", 0, False),
])
def test_update_exit_status_overrides(monkeypatch, wrapped_service, policy, prop, status, rc, proven):
    def query(cmd, **kwargs):
        if f"--property={prop}" in cmd:
            return SimpleNamespace(returncode=rc, stdout=status)
        return SimpleNamespace(returncode=0, stdout=policy if "--property=Restart" in cmd else "")
    monkeypatch.setattr(fleet, "_systemctl", query)
    assert gateway._prepare_profile_gateway_update_restart("default", 4200) == (
        "external-supervisor" if proven else "supervisor-unproven")
    assert wrapped_service == []


@pytest.mark.parametrize("missing_proof", ["foreign-main", "no-restart", "unknown-cgroup", "scope"])
def test_systemd_context_alone_does_not_claim_gateway(monkeypatch, wrapped_service, missing_proof):
    if missing_proof == "foreign-main":
        monkeypatch.setattr(fleet, "_unit_main_pid", lambda cmd, unit: 4000)
    elif missing_proof == "no-restart":
        monkeypatch.setattr(fleet, "_systemctl", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="no\n"))
    elif missing_proof == "unknown-cgroup":
        monkeypatch.setattr(pause, "_pid_cgroup", lambda pid: None)
    else:
        monkeypatch.setattr(pause, "_pid_cgroup", lambda pid: "/user.slice/session-1.scope")
    expected = "supervisor-unproven" if missing_proof == "no-restart" else "detached"
    assert gateway._prepare_profile_gateway_update_restart("default", 4200) == expected
    assert wrapped_service == ([] if missing_proof == "no-restart" else [("default", 4200)])


@pytest.mark.parametrize("policy", ["always", "on-failure", "on-abnormal", "on-abort", "on-watchdog", "no"])
@pytest.mark.parametrize("entry", ["manual", "phase"])
@pytest.mark.parametrize("refreshed_scope", [None, "user", "system"])
def test_manual_sweep_hands_wrapped_gateway_back_without_watcher(monkeypatch, wrapped_service, refreshed_scope, entry, policy):
    """Compose the actual failing late sweep with its MainPID-only inventory."""
    already_refreshed = refreshed_scope == "user"
    proven = policy in {"always", "on-failure"}
    monkeypatch.setattr(fleet, "_systemctl", lambda cmd, **kw: SimpleNamespace(
        returncode=0, stdout=policy if "--property=Restart" in cmd else ""))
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
        restarted_services=["hermes-gateway.service"] if already_refreshed else [], failed_or_stale_units=[], relaunched_profiles=[],
        externally_supervised_profiles=[], killed_pids=set(),
        restarted_scoped_units={f"{refreshed_scope}/hermes-gateway.service"} if refreshed_scope else set(),
    )
    if entry == "manual":
        fleet._restart_manual_gateways(out, 30)
    else:
        from hermes_cli import update_host_obligation, update_stage

        def restart_units(services, failures, scoped, *args):
            if refreshed_scope:
                services.append("hermes-gateway.service")
                scoped.add(f"{refreshed_scope}/hermes-gateway.service")

        monkeypatch.setattr(gateway, "is_macos", lambda: False)
        monkeypatch.setattr(fleet, "_gateway_drain_budget", lambda: 30)
        monkeypatch.setattr(fleet, "_restart_systemd_gateway_units", restart_units)
        monkeypatch.setattr(fleet, "_force_kill_stuck_gateways", lambda pids: None)
        monkeypatch.setattr(fleet, "_recover_after_restart_phase_abort", lambda *a, **kw: pytest.fail("phase aborted"))
        monkeypatch.setattr(fleet._GatewayRestartOutcome, "record_receipt", lambda *a, **kw: None)
        monkeypatch.setattr(update_stage, "publish_stage", lambda *a: None)
        monkeypatch.setattr(update_host_obligation, "mark_host_restart_completed", lambda *a: None)
        monkeypatch.setattr(fleet, "_restart_identity_sha", lambda: "test-sha")
        out = fleet._restart_gateway_fleet_after_update(None, gateway_mode=False)
        assert out.restarted_scoped_units == ({f"{refreshed_scope}/hermes-gateway.service"} if refreshed_scope else set())
    assert drained == ([4200] if proven and not already_refreshed else [])
    assert out.externally_supervised_profiles == (["default"] if proven and not already_refreshed else [])
    assert out.incomplete == (not proven and not already_refreshed)
    assert bool(out.phase_errors) == out.incomplete
    assert out.relaunched_profiles == []
    assert wrapped_service == []

@pytest.mark.platforms("linux")
@pytest.mark.parametrize("scope", ["user", "system"])
def test_real_child_parent_and_executable_property_queries(monkeypatch, tmp_path, scope):
    """Real /proc parent identity and exec, without touching a host service.

    The cgroup membership and manager are controlled; this is not a real systemd
    restart-policy integration test. The child lifetime/parent are kernel facts.
    """
    manager = tmp_path / "systemctl"
    calls = tmp_path / "calls"
    manager.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{calls}'\n"
        "case \"$*\" in\n"
        f"  *--property=MainPID*) printf '%s\\n' '{os.getpid()}' ;;\n"
        "  *--property=RestartPreventExitStatus*|*--property=SuccessExitStatus*) : ;;\n"
        "  *--property=Restart*) printf 'always\\n' ;;\n"
        "  *) exit 9 ;;\n"
        "esac\n"
    )
    manager.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    cgroup = "/user.slice/user@1000.service/hermes-gateway.service" if scope == "user" else "/system.slice/hermes-gateway.service"
    monkeypatch.setattr(pause, "_pid_cgroup", lambda pid: cgroup)
    monkeypatch.setattr(gateway, "_capture_gateway_argv", lambda pid: [])
    monkeypatch.setattr(gateway, "launch_detached_profile_gateway_restart", lambda *args: pytest.fail("watcher"))
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        try:
            assert pause._ppid(child.pid) == os.getpid()
            assert gateway._prepare_profile_gateway_update_restart("default", child.pid) == "external-supervisor"
            argv = calls.read_text().splitlines()
            assert len(argv) == 5
            assert all(("--user" in cmd) == (scope == "user") for cmd in argv)
        finally:
            child.communicate(timeout=10)


@pytest.mark.parametrize("failure", ["error-status", "os-error", "timeout"])
def test_restart_query_failure_is_not_supervisor_proof(monkeypatch, wrapped_service, failure):
    def query(*args, **kwargs):
        if failure == "os-error":
            raise OSError("manager unavailable")
        if failure == "timeout":
            raise subprocess.TimeoutExpired("systemctl", 10)
        return SimpleNamespace(returncode=1, stdout="always\n")
    monkeypatch.setattr(fleet, "_systemctl", query)
    assert gateway._prepare_profile_gateway_update_restart("default", 4200) == "supervisor-unproven"
    assert wrapped_service == []

def test_non_linux_keeps_existing_restart_selection(monkeypatch, wrapped_service):
    monkeypatch.setattr(gateway, "is_linux", lambda: False)
    monkeypatch.setattr(pause, "_respawning_service", lambda *a, **kw: pytest.fail("Linux-only query"))
    assert gateway._prepare_profile_gateway_update_restart("default", 4200) == "detached"
    assert wrapped_service == [("default", 4200)]
