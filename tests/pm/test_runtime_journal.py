"""Runtime journal behavior contracts."""

import pytest
import json
from pm.environments import install_state_dir
from hermes_cli.runtime_state import recover_publication, runtime_lock


# Recovery does not overwrite a config edited after interrupted publication.
def test_recovery_refuses_to_replace_newer_config(tmp_path, monkeypatch):
    from hermes_cli.runtime_state import recover_publication, runtime_lock
    from pm.publication import PluginSelection
    from pm import paths
    from pm.environments import install_state_dir

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(paths, "repo_root", lambda: repo)
    config = tmp_path / "config.yaml"
    config.write_bytes(b"plugins:\n  enabled: [old]\n")
    with runtime_lock(repo):
        PluginSelection({"home": str(config.parent), "enabled": ["new"], "disabled": []}).publish(repo)
        config.write_bytes(config.read_bytes() + b"model: user-choice\n")
        changed = config.read_bytes()
        with pytest.raises(RuntimeError, match="config changed"):
            recover_publication(repo)
    assert config.read_bytes() == changed
    assert (install_state_dir(repo) / "publication.json").is_file()


# Recovery refuses corrupted metadata and never overwrites unrelated config.
def test_invalid_journal_cannot_write_outside_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    outside = tmp_path / "outside" / "config.yaml"
    outside.parent.mkdir()
    outside.write_text("untouched")
    state = install_state_dir(repo)
    state.mkdir(parents=True)
    journal = state / "publication.json"
    journal.write_text(json.dumps({"config": str(outside), "previous": "eA==", "facts_before": None}))
    with runtime_lock(repo), pytest.raises(RuntimeError, match="outside Hermes state"):
        recover_publication(repo)
    assert outside.read_text() == "untouched"
    assert journal.exists()
