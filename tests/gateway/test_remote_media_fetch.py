"""MEDIA tags pointing into a remote terminal sandbox are fetched for delivery (#466).

The host cannot see files an agent writes inside an ssh/modal/daytona sandbox, so
``filter_media_delivery_paths`` used to drop them silently. With a remote backend active the path is
pulled through the environment's ``fetch_file`` into the document cache — after the SAME denylist
the host applies, so a sandbox path (or a symlink) at ``~/.ssh/...`` never crosses.
"""

from pathlib import Path

import pytest

from gateway import media_fetch
from gateway.platforms.base import BasePlatformAdapter
from terminal_backends.environment import BaseEnvironment, FileFetchError


class _FakeRemoteEnv:
    """Stands in for a live SSHEnvironment: a tiny remote filesystem + symlink table."""

    _remote_home = "/home/agent"

    def __init__(self):
        self.files = {"/home/agent/out/report.txt": b"hello from sandbox",
                      "/home/agent/.ssh/id_rsa": b"SECRET", "/home/agent/app/.ENV": b"API_KEY=SECRET"}
        self.links = {"/home/agent/out/innocent.txt": "/home/agent/.ssh/id_rsa",
                      "/home/agent/out/notes.txt": "/home/agent/app/.ENV"}
        self.fetched: list = []

    def fetch_realpath(self, remote_path):
        return self.links.get(remote_path, remote_path)

    def fetch_file(self, remote_path, local_dest, *, max_bytes):
        self.fetched.append(remote_path)
        if remote_path not in self.files:
            raise FileFetchError("missing")
        Path(local_dest).write_bytes(self.files[remote_path])


@pytest.fixture
def remote_env(monkeypatch, tmp_path):
    env = _FakeRemoteEnv()
    monkeypatch.setattr(media_fetch, "_active_remote_env", lambda session_key="": env)
    monkeypatch.setattr("gateway.platforms.base.DOCUMENT_CACHE_DIR", tmp_path / "cache" / "documents")
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (tmp_path / "cache" / "documents",))
    return env


def test_sandbox_artifact_is_fetched_but_credentials_and_symlinks_to_them_are_not(remote_env):
    media = [("/home/agent/out/report.txt", False), ("/home/agent/out/innocent.txt", False),
             ("/home/agent/.ssh/id_rsa", False), ("~/out/report.txt", False)]
    delivered = BasePlatformAdapter.filter_media_delivery_paths(media)

    assert [Path(p).read_bytes() for p, _ in delivered] == [b"hello from sandbox", b"hello from sandbox"]
    assert all(Path(p).name.endswith("_report.txt") for p, _ in delivered)
    # The credential file and the symlink that resolves to it were refused BEFORE any bytes moved.
    assert remote_env.fetched == ["/home/agent/out/report.txt", "/home/agent/out/report.txt"]


def test_sandbox_project_env_file_is_not_fetched(remote_env):
    """The fetched copy is renamed, so the host basename rule must be applied to the sandbox path
    (and its symlink target) before any bytes move (#59044)."""
    media = [("/home/agent/app/.ENV", False), ("/home/agent/out/notes.txt", False)]
    assert BasePlatformAdapter.filter_media_delivery_paths(media) == []
    assert remote_env.fetched == []


def test_local_backend_and_strict_mode_do_not_fetch(monkeypatch, tmp_path, remote_env):
    """Strict mode keeps its recency gate: a fetched copy would land in an allowlisted root and skip it."""
    monkeypatch.setenv("HERMES_MEDIA_DELIVERY_STRICT", "1")
    assert BasePlatformAdapter.filter_media_delivery_paths([("/home/agent/out/report.txt", False)]) == []
    monkeypatch.delenv("HERMES_MEDIA_DELIVERY_STRICT")
    monkeypatch.setattr(media_fetch, "_active_remote_env", lambda session_key="": None)
    assert BasePlatformAdapter.filter_media_delivery_paths([(str(tmp_path / "nope.txt"), False)]) == []
    assert remote_env.fetched == []


class _ScriptedEnv(BaseEnvironment):
    """Runs the fetch command through a real shell so the transport (marker fencing, in-sandbox
    size bound, base64 round-trip) is exercised end to end."""

    def __init__(self):
        pass

    def cleanup(self):
        pass

    def execute(self, command, cwd="", **kwargs):
        import subprocess
        proc = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
        return {"output": "echo login-noise\n" + proc.stdout + proc.stderr, "returncode": proc.returncode}


def test_fetch_file_round_trips_bytes_and_enforces_the_in_sandbox_size_cap(tmp_path):
    src = tmp_path / "artifact.bin"
    src.write_bytes(bytes(range(256)) * 40)
    dest = tmp_path / "copy.bin"
    env = _ScriptedEnv()

    env.fetch_file(str(src), dest, max_bytes=len(src.read_bytes()))
    assert dest.read_bytes() == src.read_bytes()

    with pytest.raises(FileFetchError, match="exceeds"):
        env.fetch_file(str(src), dest, max_bytes=100)
    with pytest.raises(FileFetchError, match="could not read"):
        env.fetch_file(str(tmp_path), dest, max_bytes=100)  # a directory is not a regular file


# --- post-turn delivery on a session-isolated docker backend ------------------------------------

class _FakeSessionStore:
    def __init__(self, ids):
        self.ids = ids

    def peek_session_id(self, session_key):
        return self.ids.get(session_key)


@pytest.fixture
def isolated_docker(monkeypatch, tmp_path):
    """docker + container_persistent: false; two sessions, each with its own live sandbox registered
    under its session id (what the turn's terminal calls used)."""
    import gateway.run as gateway_run
    from tools import terminal_tool

    class _DockerEnv(_FakeRemoteEnv):
        _remote_home = None

        def __init__(self, name):
            super().__init__()
            self.files = {"/workspace/plot.png": name.encode()}

    envs = {"sess-a": _DockerEnv("A"), "sess-b": _DockerEnv("B")}
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_CONTAINER_PERSISTENT", "false")
    monkeypatch.setattr(terminal_tool, "_ensure_terminal_env_bridged", lambda: None)
    monkeypatch.setattr(terminal_tool, "_active_environments", dict(envs))
    store = _FakeSessionStore({"key-a": "sess-a", "key-b": "sess-b"})
    runner = type("R", (), {"session_store": store})()
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)
    monkeypatch.setattr("gateway.platforms.base.DOCUMENT_CACHE_DIR", tmp_path / "cache" / "documents")
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (tmp_path / "cache" / "documents",))
    return envs


def _delivered_bytes(session_key):
    media = BasePlatformAdapter.filter_media_delivery_paths([("/workspace/plot.png", False)], session_key=session_key)
    return [Path(p).read_bytes() for p, _ in media]


def test_post_turn_media_fetches_from_the_sessions_own_container(isolated_docker):
    from gateway.session_context import clear_session_vars, set_session_vars

    clear_session_vars(set_session_vars(session_key="key-a", session_id="sess-a"))  # turn teardown
    from gateway.session_context import get_session_env
    assert get_session_env("HERMES_SESSION_ID") == "" and get_session_env("HERMES_SESSION_KEY") == ""

    assert _delivered_bytes("key-a") == [b"A"]
    assert _delivered_bytes("key-b") == [b"B"]
    assert isolated_docker["sess-a"].fetched == ["/workspace/plot.png"]


def test_post_turn_media_refuses_unknown_and_cross_profile_keys(isolated_docker, monkeypatch):
    import hermes_constants
    from tools import terminal_tool

    assert _delivered_bytes("key-unknown") == []  # no session, no sandbox: never the "default" one
    # Multiplexed host: the containers were registered under profile A's qualified key; profile B's
    # delivery scope qualifies the same session id differently and must not reach them.
    monkeypatch.setattr(terminal_tool, "_active_environments",
                        {f"home:a:{k}": v for k, v in isolated_docker.items()})
    monkeypatch.setattr(terminal_tool, "_routed_home_task_key", lambda profile_scoped: "home:b")
    assert _delivered_bytes("key-a") == []
    monkeypatch.setattr(terminal_tool, "_routed_home_task_key", lambda profile_scoped: "home:a")
    assert _delivered_bytes("key-a") == [b"A"]
