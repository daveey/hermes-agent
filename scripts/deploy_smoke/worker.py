"""Disposable offline worker; imports application code only after installing the I/O fence."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import socket
import sys
import threading
import urllib.error
import urllib.request


def _read_only_git(argv) -> bool:
    if not isinstance(argv, (list, tuple)) or len(argv) < 2 or Path(str(argv[0])).name != "git":
        return False
    return (argv[1] in {"rev-parse", "describe", "show", "log", "rev-list"}
            or list(argv[1:]) in (["branch", "--show-current"],
                                  ["--no-optional-locks", "status", "--porcelain", "-uno"],
                                  ["tag", "--merged", "HEAD", "--list", "v[0-9]*"]))


class OfflineFence:
    """Only the owned HTTP socket is reachable, including by plugin/background threads.

    This is a regression tripwire, not a sandbox for malicious Python plugins.
    Children are refused except read-only git identity probes used at app import.
    """

    def __init__(self) -> None:
        self.port: int | None = None
        self.violations: list[str] = []

    def __call__(self, event: str, args: tuple) -> None:
        checks = {
            "socket.connect": lambda: not (isinstance(args[1], tuple)
                                           and args[1][:2] == ("127.0.0.1", self.port)),
            "socket.bind": lambda: args[1] not in (("127.0.0.1", 0), ("::1", 0)),
            "subprocess.Popen": lambda: not _read_only_git(args[1]),
        }
        dns_events = {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}
        forbidden = {"os.system", "os.posix_spawn", "os.fork", "socket.sendto", "socket.sendmsg"}
        check = checks.get(event)
        refused = (check() if check is not None else
                   (event in dns_events and args[0] != "127.0.0.1") or event in forbidden)
        if refused:
            detail = f"offline smoke refused {event}: {args!r}"
            self.violations.append(detail)
            raise OSError(detail)


def load_mods(mods_dir: Path, home: Path) -> dict:
    source = mods_dir / "plugins" / "session-panel"
    if not (source / "plugin.yaml").is_file() or not (source / "__init__.py").is_file():
        return {"ok": False, "error": f"real hermes-mods session-panel plugin missing at {source}"}
    destination = home / "plugins" / "session-panel"
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"))
    # Mods plugins share real sibling helpers; copying keeps all writes disposable.
    for helper in source.parent.glob("*.py"):
        shutil.copy2(helper, destination.parent / helper.name)
    # Real discovery + import + register(), never a synthetic substitute plugin.
    from hermes_cli.plugins import discover_plugins, get_plugin_manager
    discover_plugins()
    loaded = get_plugin_manager()._plugins.get("session-panel")
    ok = bool(loaded and loaded.enabled and loaded.module and not loaded.error)
    return {"ok": ok, "source": str(source), "error": loaded.error if loaded else "not discovered"}


def check_routes(base: str, token: str, *, plugin_loaded: bool) -> list[dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    checks = [
        ("/api/health", {}, 200, lambda x: x.get("ok") is True and isinstance(x.get("api_protocol_version"), int)),
        ("/api/host/identity", {}, 401, lambda x: x.get("detail") == "Unauthorized"),
        ("/api/host/identity", {"Authorization": f"Bearer {token}"}, 200,
         lambda x: x.get("ok") is True and x.get("pid") == os.getpid()),
    ]
    if plugin_loaded:
        checks.append(("/api/plugins/session-panel/status", {"Authorization": f"Bearer {token}"}, 200,
                       lambda x: isinstance(x.get("feed"), str) and x.get("running") is False))
    results = []
    for path, headers, expected, validate in checks:
        request = urllib.request.Request(base + path, headers=headers)
        try:
            response = opener.open(request, timeout=1)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            body = json.load(response)
            results.append({"path": path, "authenticated": bool(headers), "status": response.status,
                            "ok": response.status == expected and validate(body)})
    return results


def smoke(mods_dir: Path, fence: OfflineFence) -> dict:
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(json.dumps({
        "plugins": {"enabled": ["session-panel"], "load_timeout_seconds": 2},
        "local_runtime": {"enabled": False},
    }), encoding="utf-8")
    plugin = load_mods(mods_dir, home)
    import uvicorn
    from hermes_cli import web_server

    app = web_server.app
    app.state.bound_host = "127.0.0.1"
    app.state.auth_required = False
    ready = threading.Event()

    class ReadyServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            ready.set()

    # Do not start live gateway/cron/MCP/bootstrap services in a pre-flip probe.
    server = ReadyServer(uvicorn.Config(app, lifespan="off", log_level="error", access_log=False))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        fence.port = listener.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            if not ready.wait(2):
                raise RuntimeError("fixture HTTP server did not start within 2s")
            routes = check_routes(f"http://127.0.0.1:{fence.port}", web_server._SESSION_TOKEN,
                                  plugin_loaded=plugin["ok"])
        finally:
            server.should_exit = True
            thread.join(2)
        if thread.is_alive():
            raise RuntimeError("fixture HTTP server did not stop within 2s")
    return {"ok": plugin["ok"] and all(r["ok"] for r in routes) and not fence.violations,
            "mode": "offline-http-no-lifespan", "plugin": plugin, "routes": routes,
            "offline_violations": fence.violations}


def main() -> int:
    fence = OfflineFence()
    sys.addaudithook(fence)
    try:
        result = smoke(Path(sys.argv[1]), fence)
    except Exception as exc:
        logging.getLogger(__name__).exception("Offline smoke failed")
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                  "offline_violations": fence.violations}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
