"""The sync update-lock gate is transparent only after its home and inner command verify."""
from pathlib import Path
import plistlib
import subprocess
import sys

import pytest

from hermes_cli import gateway as gw
from hermes_cli.gateway_runtime_service_identity import verify_launchd_loaded, verify_launchd_plist
from tests.hermes_cli.test_gateway_runtime_service import _launchd_gateway_command


@pytest.fixture
def sync_plist(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    command = _launchd_gateway_command(tmp_path, monkeypatch, store=True)
    monkeypatch.setattr(gw, "get_launchd_label", lambda: "ai.hermes.gateway")
    definition = plistlib.loads(gw.generate_launchd_plist().encode())
    # Both current Local Network wrappers and older direct installer commands are gated by sync.
    definition["ProgramArguments"] = [sys.executable, str(home / "bin/hermes-gateway-launcher"),
                                      "--home", str(home), "--", *command]
    return home, definition


def _loaded(definition):
    argv = definition["ProgramArguments"]
    return ("gui/123/ai.hermes.gateway = {\n\tstate = not running\n\tprogram = " + argv[0]
            + "\n\targuments = {\n" + "".join("\t\t" + arg + "\n" for arg in argv)
            + "\t}\n\tenvironment = {\n"
            + "".join(f"\t\t{key} => {value}\n" for key, value in definition["EnvironmentVariables"].items())
            + "\t}\n}")


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("case,reason", [
    ("valid", None), ("inline", None), ("local_network", None), ("alias", None),
    ("profile_root", None), ("profile_local", None),
    ("foreign_path", "service_identity_unverified"), ("relative_path", "service_identity_unverified"),
    ("wrong_home", "profile_mismatch"), ("foreign_home", "foreign_root"),
    ("extra_flag", "service_identity_unverified"), ("no_separator", "service_identity_unverified"),
    ("no_home_flag", "service_identity_unverified"), ("empty_inner", "service_identity_unverified"),
    ("shell", "service_identity_unverified"), ("shell_prefix", "service_identity_unverified"),
    ("not_python", "service_identity_unverified"), ("relative_python", "service_identity_unverified"),
    ("foreign_inner", "service_identity_unverified"), ("legacy_inner", "service_identity_unverified"),
    ("wrong_environment", "profile_mismatch"),
])
def test_sync_launcher_identity(sync_plist, tmp_path, monkeypatch, case, reason):
    home, definition = sync_plist
    argv = definition["ProgramArguments"]
    if case == "inline":
        argv[5:] = _launchd_gateway_command(tmp_path, monkeypatch, store=False)
    if case == "local_network":
        from hermes_cli.gateway_launchd import launchd_program_arguments
        argv[5:] = launchd_program_arguments(argv[5:], home / "logs/gateway.log", home / "logs/gateway.error.log")
    if case == "alias":
        alias = tmp_path / "alias"
        alias.symlink_to(home, target_is_directory=True)
        argv[1], argv[3] = str(alias / "bin/hermes-gateway-launcher"), str(alias)
    if case.startswith("profile_"):
        home = home / "profiles/worker"
        home.mkdir(parents=True)
        argv[3] = str(home)
        definition["EnvironmentVariables"]["HERMES_HOME"] = str(home)
        if case == "profile_local":
            argv[1] = str(home / "bin/hermes-gateway-launcher")
    edits = {
        "foreign_path": (1, str(tmp_path / "elsewhere/bin/hermes-gateway-launcher")),
        "relative_path": (1, "bin/hermes-gateway-launcher"),
        "wrong_home": (3, str(tmp_path / "other")),
        "foreign_home": (3, str(tmp_path / "elsewhere/.hermes")),
        "no_separator": (4, "--quiet"), "no_home_flag": (2, "--home=ignored"),
        "shell_prefix": (0, "/tmp/$(id)/python3"), "not_python": (0, "/bin/sh"),
        "relative_python": (0, "python3"),
    }
    if case in edits:
        index, value = edits[case]
        argv[index] = value
    if case == "extra_flag":
        argv.insert(4, "--extra")

    if case == "empty_inner":
        del argv[5:]
    if case == "shell":
        argv.extend([";", "id"])

    if case == "foreign_inner":
        argv[5:] = [str(tmp_path / "foreign/hermes"), "gateway", "run"]
    if case == "legacy_inner":
        argv[5:] = [sys.executable, "-m", "hermes_cli.main", "gateway", "run"]
    if case == "wrong_environment":
        definition["EnvironmentVariables"]["HERMES_HOME"] = str(tmp_path / "other")
    for verify in (lambda: verify_launchd_plist(definition, "ai.hermes.gateway", home),
                   lambda: verify_launchd_loaded(_loaded(definition), home, uid=123, username="owner")):
        if reason:
            with pytest.raises(ValueError, match=reason):
                verify()
        else:
            verify()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("case,current", [("valid", True), ("foreign_path", False), ("wrong_home", False),
                                         ("tampered_inner", False), ("other_drift", False),
                                         ("signed_gate", True), ("wrong_label_env", False), ("foreign_env", False)])
def test_status_compares_inside_validated_sync_gate(sync_plist, tmp_path, monkeypatch, capsys, case, current):
    _home, definition = sync_plist
    # Use precisely the currently generated inner argv, including its Local Network wrapper.
    definition["ProgramArguments"][5:] = plistlib.loads(gw.generate_launchd_plist().encode())["ProgramArguments"]
    if case in {"signed_gate", "wrong_label_env", "foreign_env"}:
        from hermes_cli.gateway_launchd import _timestamped_stderr_gateway_command
        definition["ProgramArguments"][5:] = _timestamped_stderr_gateway_command(
            _home / "logs/gateway.error.log", external_supervisor=True)
        definition["EnvironmentVariables"]["HERMES_LAUNCHD_LABEL"] = "ai.hermes.gateway"
    if case == "wrong_label_env":
        definition["EnvironmentVariables"]["HERMES_LAUNCHD_LABEL"] = "ai.hermes.foreign"
    if case == "foreign_env":
        definition["EnvironmentVariables"]["UNEXPECTED_OVERRIDE"] = "1"
    if case == "foreign_path":
        definition["ProgramArguments"][1] = str(tmp_path / "foreign/bin/hermes-gateway-launcher")
    if case == "wrong_home":
        definition["ProgramArguments"][3] = str(tmp_path / "other")
    if case == "tampered_inner":
        definition["ProgramArguments"].append("--injected")
    if case == "other_drift":
        definition["ExitTimeOut"] = 999
    path = tmp_path / "ai.hermes.gateway.plist"
    path.write_bytes(plistlib.dumps(definition))
    original = path.read_bytes()
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: path)
    monkeypatch.setattr(gw, "_launchd_unsupported_marker_exists", lambda: False)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda **k: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, '"PID" = 123;', ""))
    assert gw.launchd_plist_is_current() is current
    gw.launchd_status()
    output = capsys.readouterr().out
    assert ("Service definition matches" in output) is current
    assert ("Service definition is stale" in output) is not current
    assert path.read_bytes() == original


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("loaded", [False, True])
@pytest.mark.parametrize("tampered", [False, True])
def test_ensure_json_starts_only_the_verified_sync_service(sync_plist, tmp_path, monkeypatch, capsys, loaded, tampered):
    """Exercise ensure's CLI, discovery and start; only launchctl and post-start readiness are inert."""
    import json
    import os
    import pwd
    from types import SimpleNamespace
    from hermes_cli import gateway_runtime as runtime, gateway_runtime_service as service
    from hermes_cli.gateway_runtime_cli import cmd_gateway_ensure

    _home, definition = sync_plist
    if tampered:
        definition["ProgramArguments"][3] = str(tmp_path / "other")
    path = tmp_path / "Library/LaunchAgents/ai.hermes.gateway.plist"
    path.parent.mkdir(parents=True)
    path.write_bytes(plistlib.dumps(definition))
    original = path.read_bytes()
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path), pw_name="owner"))
    monkeypatch.setattr(service, "service_suffix", lambda target: "")
    # Select the backend under test explicitly, without pretending this interpreter runs on macOS.
    monkeypatch.setattr(service, "discover_existing_gateway_service", service._launchd)
    starts = []

    def run(argv, *a, **k):
        if argv[1] == "print":
            output = _loaded(definition) if loaded and argv[2].startswith("gui/") else ""
            return subprocess.CompletedProcess(argv, 0 if output else 113, output, "")
        assert argv[1] == ("kickstart" if loaded else "bootstrap")
        starts.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(service, "_run", run)
    endpoint = runtime.GatewayEndpoint("default", "test-owner", 1, 1, "http://127.0.0.1:1234", "launchd", frozenset())
    monkeypatch.setattr(runtime, "discover_gateway_endpoint", lambda *a, **k: (
        runtime.GatewayDiscovery("ready", endpoint) if starts else runtime.GatewayDiscovery("absent")))
    with pytest.raises(SystemExit) as exit_info:
        cmd_gateway_ensure(SimpleNamespace(timeout=3, json=True))
    result = json.loads(capsys.readouterr().out)
    assert exit_info.value.code == (4 if tampered else 0)
    assert result["state"] == ("inaccessible" if tampered else "ready")
    assert result["reason_code"] == ("profile_mismatch" if tampered else None)
    assert len(starts) == (0 if tampered else 1)
    if starts:
        assert list(starts[0]) == (["launchctl", "kickstart", f"gui/{os.getuid()}/ai.hermes.gateway"] if loaded else
                             ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)])
    assert path.read_bytes() == original


@pytest.mark.parametrize("definition", [[], {}, {"ProgramArguments": "bad"}, {"ProgramArguments": [1]}])
def test_malformed_plist_is_not_current(tmp_path, monkeypatch, definition):
    path = tmp_path / "gateway.plist"
    path.write_bytes(plistlib.dumps(definition))
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: path)
    assert not gw.launchd_plist_is_current()


@pytest.mark.parametrize("raw", [b"not a plist", b'<?xml version="1.0"?><plist version="1.0"><dict>'])
def test_unparseable_plist_is_stale_not_a_status_crash(tmp_path, monkeypatch, raw):
    path = tmp_path / "gateway.plist"
    path.write_bytes(raw)
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: path)
    assert not gw.launchd_plist_is_current()
