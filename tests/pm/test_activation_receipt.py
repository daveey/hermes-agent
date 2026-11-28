"""Actual activation over disposable payloads; receipts follow all side effects."""
import json
import os
import sys

import pytest

from pm import activation_receipt as receipt, environments as env


@pytest.fixture
def payload(tmp_path, monkeypatch):
    root = tmp_path / "core"
    root.mkdir()
    venv = tmp_path / "venv"
    venv.mkdir()
    (tmp_path / "manifest.json").write_text(json.dumps({"repo": "core", "venv": "venv"}))
    selected = env.site_packages(venv)
    selected.mkdir(parents=True)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(receipt, "_receipt", None)
    return root, selected


def test_success_is_after_pth_and_environment_mutation(payload):
    root, selected = payload
    (selected / "receipt.pth").write_text(
        "import sys; sys._activation_during_pth = __import__('pm.activation_receipt', "
        "fromlist=['observation']).observation()\n")
    try:
        assert env.activate_dependencies(root) is None
        assert sys._activation_during_pth["state"] == "in_progress"
        assert not sys._activation_during_pth["completed"]
        assert receipt.observation()["state"] == "activated"
        assert receipt.observation()["completed"]
        import hashlib
        assert receipt.observation()['selected_site_path_sha256'] == hashlib.sha256(
            str(selected).encode('utf-8', 'surrogatepass')).hexdigest()
        assert 'selected_site_path_sha256' not in sys._activation_during_pth
        assert sys.path[:2] == [str(root), str(selected)]
        assert os.environ["PYTHONPATH"] == os.pathsep.join([str(root), str(selected)])
        assert "VIRTUAL_ENV" not in os.environ
    finally:
        vars(sys).pop("_activation_during_pth", None)


def test_early_return_cannot_reuse_success(payload):
    root, selected = payload
    env.activate_dependencies(root)
    selected.rmdir()
    env.activate_dependencies(root)
    assert receipt.observation()["state"] == "external_environment"
    assert not receipt.observation()["completed"]
    assert 'selected_site_path_sha256' not in receipt.observation()


def test_registration_is_not_completion(payload, monkeypatch):
    from hermes_cli import code_attestation
    from pm import dependency_imports

    root, selected = payload
    registered = []
    monkeypatch.setattr(code_attestation, "register_dependency_environment",
                        lambda path: registered.append((path, receipt.observation())))
    def fail_selection(*args):
        raise ValueError("fixture selection failure")
    monkeypatch.setattr(dependency_imports, "select_wheel_sources", fail_selection)
    with pytest.raises(ValueError):
        env.activate_dependencies(root)
    assert registered[0][0] == selected
    assert registered[0][1]["state"] == "in_progress"
    assert not registered[0][1]["completed"]
    assert receipt.observation()["state"] == "failed"
    assert not receipt.observation()["completed"]
    assert 'selected_site_path_sha256' not in receipt.observation()


def test_pth_exception_never_completes(payload):
    root, selected = payload
    (selected / "fail.pth").write_text("import sys; sys.exit(7)\n")
    with pytest.raises(SystemExit):
        env.activate_dependencies(root)
    assert receipt.observation()["state"] == "failed"
    assert not receipt.observation()["completed"]
    assert 'selected_site_path_sha256' not in receipt.observation()


def test_missing_site_selection_and_broken_committed_record(payload):
    root, selected = payload
    state = env.install_state_dir(root)
    state.mkdir(parents=True)
    selected.rmdir()
    env.activate_dependencies(root)
    assert receipt.observation()["state"] == "selection_without_site_packages"
    assert not receipt.observation()["completed"]
    assert 'selected_site_path_sha256' not in receipt.observation()
    (state / "facts.json").write_text("invalid json")
    with pytest.raises(RuntimeError):
        env.activate_dependencies(root)
    assert receipt.observation()["state"] == "failed"


def test_original_environment_and_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(receipt, "_receipt", None)
    assert receipt.observation() == {"state": "unknown", "completed": False}
    monkeypatch.setattr(env, "_require_own_dependencies", lambda root: None)
    env.activate_dependencies(tmp_path)
    assert receipt.observation()["state"] == "original_environment"
    assert not receipt.observation()["completed"]
    assert 'selected_site_path_sha256' not in receipt.observation()


def test_recursive_activation_is_not_a_single_selection(payload, monkeypatch):
    from pm import dependency_imports
    root, _ = payload
    original = dependency_imports.select_wheel_sources
    entered = False
    def recurse(*args):
        nonlocal entered
        if not entered:
            entered = True
            env.activate_dependencies(root)
        return original(*args)
    monkeypatch.setattr(dependency_imports, 'select_wheel_sources', recurse)
    env.activate_dependencies(root)
    assert receipt.observation()['state'] == 'overlapping_activation'
    assert not receipt.observation()['completed']
    assert 'selected_site_path_sha256' not in receipt.observation()
    env.activate_dependencies(root)
    assert receipt.observation()['completed']


def test_concurrent_activation_receipts_remain_incomplete_until_all_return(payload, monkeypatch):
    import threading
    root, _ = payload
    entered, release = threading.Event(), threading.Event()
    original = env._activate_dependencies
    def blocked(path):
        entered.set()
        assert release.wait(10)
        return original(path)
    monkeypatch.setattr(env, '_activate_dependencies', blocked)
    worker = threading.Thread(target=env.activate_dependencies, args=(root,))
    worker.start()
    assert entered.wait(10)
    monkeypatch.setattr(env, '_activate_dependencies', original)
    try:
        env.activate_dependencies(root)
        assert receipt.observation()['state'] == 'in_progress'
        assert not receipt.observation()['completed']
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    assert receipt.observation()['state'] == 'overlapping_activation'
    assert not receipt.observation()['completed']
