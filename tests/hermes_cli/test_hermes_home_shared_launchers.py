"""A launch under another HERMES_HOME must not rebind shared launchers (#123238).

The checkout's ``.hermes/bin`` launchers are shared by every data root and by
the ``~/.local/bin`` shims. Rewriting them to the launching root's store
Python bricks ``hermes`` once that root is deleted. The launching process must
still relaunch into its own root's Python.
"""
import json
import os
from pathlib import Path

import pm
import pytest
from hermes_cli import _launchers
from hermes_cli import venv_sync


def _make_home(base: Path, name: str) -> tuple[Path, Path]:
    """A fake data root whose store records one live interpreter."""
    home = base / name
    store = home / "tools"
    entry = store / f"python-{name}"
    python = entry / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.touch()
    exe = entry / "python.exe"
    exe.touch()
    (store / "facts.json").write_text(json.dumps({
        "schema": 1,
        "packages": {"python": {"version": "fixture", "entry": entry.name}},
    }), encoding="utf-8")
    # resolve_store_python answers entry/bin/python3 on POSIX, entry/python.exe on Windows.
    return home, exe if os.name == "nt" else python


def _repoint_store(home: Path, name: str) -> Path:
    """Move the fake store's recorded interpreter to a new live entry."""
    store = home / "tools"
    entry = store / f"python-{name}"
    python = entry / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.touch()
    exe = entry / "python.exe"
    exe.touch()
    (store / "facts.json").write_text(json.dumps({
        "schema": 1,
        "packages": {"python": {"version": "fixture", "entry": entry.name}},
    }), encoding="utf-8")
    return exe if os.name == "nt" else python


def _make_repo(base: Path) -> Path:
    repo = base / "checkout"
    (repo / ".git").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n', encoding="utf-8")
    (repo / "install-stamp.json").write_text(json.dumps({"updateMechanism": "self"}), encoding="utf-8")
    return repo


def _isolate(tmp_path, monkeypatch, home: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)


def _publish(repo: Path) -> dict[str, bytes]:
    local = repo / ".hermes" / "bin"
    written = _launchers.ensure_install_launchers(repo, local)
    assert len(written) == len(_launchers.ENTRY_POINTS), written
    return {Path(p).name: Path(p).read_bytes() for p in written}


# Every lane: the guard reads native .exe and .cmd launchers on Windows, POSIX wrappers elsewhere.
@pytest.mark.platforms("any")
def test_temp_home_prepare_launch_relaunches_without_rebinding(tmp_path, monkeypatch):
    # An apostrophe in the owner's path: the guard must read back what the writer quoted.
    default_home, _ = _make_home(tmp_path, "owner's home")
    temp_home, temp_python = _make_home(tmp_path, "temp")
    repo = _make_repo(tmp_path)

    _isolate(tmp_path, monkeypatch, default_home)
    before = _publish(repo)

    _isolate(tmp_path, monkeypatch, temp_home)
    monkeypatch.setattr(pm, "venv_is_current", lambda **kwargs: True)
    target = venv_sync.prepare_launch(repo, [])
    assert target is not None
    assert target.resolve() == temp_python.resolve()
    for name, content in before.items():
        assert (repo / ".hermes" / "bin" / name).read_bytes() == content


@pytest.mark.platforms("any")
def test_missing_dead_and_same_store_launchers_still_publish(tmp_path, monkeypatch):
    default_home, _ = _make_home(tmp_path, "default")
    temp_home, temp_python = _make_home(tmp_path, "temp")
    repo = _make_repo(tmp_path)
    _isolate(tmp_path, monkeypatch, default_home)

    # Missing launchers are published.
    before = _publish(repo)

    # A same-store repin is published.
    repinned = _repoint_store(default_home, "repin")
    after = _publish(repo)
    assert after != before
    assert all(_launchers._launcher_python(repo / ".hermes" / "bin" / name) == repinned for name in after)

    # A launcher whose interpreter died with its root is repaired, not kept: the bricked
    # state of #123238 heals on the next launch from any live root.
    repinned.unlink()
    _isolate(tmp_path, monkeypatch, temp_home)
    healed = _publish(repo)
    assert all(_launchers._launcher_python(repo / ".hermes" / "bin" / name) == temp_python for name in healed)


def _write_dead_exe(target: Path, missing_python: Path) -> None:
    """distlib-shaped launcher: loader stub, '#!<python> -I' shebang, zip."""
    import io
    import zipfile

    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("__main__.py", "raise SystemExit(0)\n")
    target.write_bytes(b"MZ" + b"\x00" * 64 + b"#!" + str(missing_python).encode()
                       + b" -I" + payload.getvalue())


@pytest.mark.platforms("windows")  # PATHEXT picks .exe before .cmd on Windows only
def test_dead_exe_never_shadows_kept_cmd(tmp_path, monkeypatch):
    _default_home, default_python = _make_home(tmp_path, "default")
    temp_home, _ = _make_home(tmp_path, "temp")
    repo = _make_repo(tmp_path)
    local = repo / ".hermes" / "bin"
    local.mkdir(parents=True)
    _write_dead_exe(local / "hermes.exe", tmp_path / "gone" / "python.exe")
    (local / "hermes.cmd").write_text(
        f'@echo off\r\n"{default_python}" -I -c "eA==" %*\r\n', encoding="utf-8")
    assert _launchers._launcher_python(local / "hermes.exe") == tmp_path / "gone" / "python.exe"

    _isolate(tmp_path, monkeypatch, temp_home)
    written = [Path(path) for path in _launchers.ensure_install_launchers(repo, local)]
    # The shared .cmd is live and foreign, so it is kept — and the dead .exe
    # that would have run instead of it is gone.
    assert local / "hermes.cmd" in written
    assert not (local / "hermes.exe").exists()


@pytest.mark.platforms("any")
def test_ephemeral_worker_home_never_poisons_shared_launcher(tmp_path, monkeypatch):
    """A worker run with HERMES_HOME under /tmp/hermes-work/<run_id>/.hermes (or
    Caches/hermes-worker/work/<run_id>/.hermes) must never write its ephemeral
    Python interpreter into <repo>/.hermes/bin/hermes."""
    repo = _make_repo(tmp_path / "permanent")
    local = repo / ".hermes" / "bin"

    for ephemeral_base in (
        tmp_path / "hermes-work" / "run-42",
        tmp_path / "Library" / "Caches" / "hermes-worker" / "work" / "run-99",
        tmp_path / ".local" / "state" / "hermes-hub-worker" / "work" / "run-100",
        tmp_path / ".local" / "state" / "hermes-vetter-controller" / "work" / "run-100",
        tmp_path / ".local" / "state" / "hermes-worker" / "work" / "run-100",
    ):
        ephemeral_home, ephemeral_python = _make_home(ephemeral_base, ".hermes")
        _isolate(tmp_path / "permanent", monkeypatch, ephemeral_home)

        assert _launchers._is_ephemeral_launcher_python(ephemeral_python, repo) is True
        assert _launchers.resolve_store_python(repo, publication=True) is None
        assert _launchers.stage_launcher("hermes", repo, local) is None
        assert _launchers.mint_launcher("hermes", repo, local, ephemeral_python, None) is None
        assert _launchers.ensure_install_launchers(repo, local) == []
        assert not (local / "hermes").exists()


@pytest.mark.platforms("any")
def test_ephemeral_worker_home_falls_back_to_permanent_parent_store(tmp_path, monkeypatch):
    """When the shared checkout sits inside a permanent .hermes home with its own
    tools/, publishing under an ephemeral HERMES_HOME binds the permanent store's
    Python rather than the ephemeral run's Python."""
    permanent_home, permanent_python = _make_home(tmp_path, ".hermes")
    repo = permanent_home / "hermes-agent"
    (repo / ".git").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n', encoding="utf-8")
    (repo / "install-stamp.json").write_text(json.dumps({"updateMechanism": "self"}), encoding="utf-8")

    ephemeral_home, ephemeral_python = _make_home(tmp_path / "hermes-work" / "run-77", ".hermes")
    _isolate(tmp_path, monkeypatch, ephemeral_home)

    # Without an existing launcher, publication must bind permanent_python, never ephemeral_python.
    published = _publish(repo)
    assert published
    for name in published:
        bound = _launchers._launcher_python(repo / ".hermes" / "bin" / name)
        assert bound is not None
        assert bound.resolve() == permanent_python.resolve()
        assert bound.resolve() != ephemeral_python.resolve()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("parent", ["hermes-hub-worker", "hermes-worker", "hermes-vetter-controller"])
def test_state_worker_python_is_scoped_to_its_run(parent):
    run_root = Path("/home/ubuntu/.local/state") / parent / "work" / "12345678-1234-1234-1234-123456789abc"
    python = run_root / ".hermes/tools/python-3.14.9/bin/python3"
    assert _launchers._is_ephemeral_launcher_python(
        python, Path("/home/launcher-fixture/.hermes/hermes-agent"),
    ) is True
    assert _launchers._is_ephemeral_launcher_python(python, run_root / "checkout") is False
    assert _launchers._is_ephemeral_launcher_python(
        python, run_root.parent / "other-run" / "checkout",
    ) is True


@pytest.mark.platforms("any")
def test_ephemeral_tmp_python_rejected_for_non_tmp_repo():
    """Generic /tmp Python paths are rejected when the checkout itself is outside /tmp."""
    repo = Path("/home/launcher-fixture/.hermes/hermes-agent")
    assert _launchers._is_ephemeral_launcher_python(
        Path("/tmp/scratch-home/.hermes/tools/python-3.14.9/bin/python3"),
        repo,
    ) is True
    assert _launchers._is_ephemeral_launcher_python(
        Path("/home/launcher-fixture/.hermes/tools/python-3.14.9/bin/python3"),
        repo,
    ) is False


@pytest.mark.platforms("any")
def test_pytest_inside_worker_run_root_still_publishes(tmp_path, monkeypatch):
    """When both checkout and fake home live inside the SAME hermes-work/<run_id>
    directory (e.g. pytest running inside a worker job), publication still succeeds."""
    for worker_run_root in (
        tmp_path / "hermes-work" / "run-101" / "tmp" / "pytest-case",
        tmp_path / "Library" / "Caches" / "hermes-worker" / "work" / "run-102" / "tmp" / "pytest-case",
        tmp_path / ".local" / "state" / "hermes-hub-worker" / "work" / "run-103" / "tmp" / "pytest-case",
        tmp_path / ".local" / "state" / "hermes-vetter-controller" / "work" / "run-104" / "tmp" / "pytest-case",
    ):
        home, python_exe = _make_home(worker_run_root, "default")
        repo = _make_repo(worker_run_root)
        _isolate(worker_run_root, monkeypatch, home)

        assert _launchers._is_ephemeral_launcher_python(python_exe, repo) is False
        assert _launchers.resolve_store_python(repo, publication=True) == python_exe
        published = _publish(repo)
        assert published
        for name in published:
            assert _launchers._launcher_python(repo / ".hermes" / "bin" / name) == python_exe


@pytest.mark.platforms("any")
def test_non_ephemeral_runtime_dir_and_empty_home_do_not_leak_host_store(tmp_path, monkeypatch):
    """For non-ephemeral homes with no tree store, publication honors a non-ephemeral
    HERMES_RUNTIME_DIR and otherwise returns None rather than falling back to host ~/.hermes/tools."""
    host_home, _host_python = _make_home(tmp_path / "host-user", ".hermes")
    isolated_home = tmp_path / "isolated-home"
    isolated_home.mkdir(parents=True)
    runtime_home, runtime_python = _make_home(tmp_path / "custom-runtime", "rt")
    repo = _make_repo(tmp_path / "workspace")

    # Point platform default home at host_home (which HAS a tools/ store).
    monkeypatch.setenv("HOME", str(host_home.parent))
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(host_home.parent))
    monkeypatch.setenv("HERMES_HOME", str(isolated_home))
    monkeypatch.delenv("HERMES_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)

    # Empty non-ephemeral isolated home must return None, not host_python.
    assert _launchers.resolve_store_python(repo, publication=True) is None

    # Non-ephemeral HERMES_RUNTIME_DIR must win over host_python.
    monkeypatch.setenv("HERMES_RUNTIME_DIR", str(runtime_home / "tools"))
    assert _launchers.resolve_store_python(repo, publication=True) == runtime_python
