"""``hermes-ui-api`` / ``python -m hermes_cli.ui_api`` entrypoint."""
import argparse
import os
import signal
from contextlib import contextmanager


def main():
    parser = argparse.ArgumentParser(description="Stateless Hermes Desktop/plugin HTTP API (loopback only)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9151)
    args = parser.parse_args()
    if not os.environ.get("HERMES_DASHBOARD_SESSION_TOKEN"):
        parser.error("Set HERMES_DASHBOARD_SESSION_TOKEN (or file:<path>) to the dashboard session credential")
    from hermes_cli.ui_api.server import create_app
    import uvicorn
    try:
        app = create_app(host=args.host)
    except ValueError as exc:
        parser.error(str(exc))
    class UIApiServer(uvicorn.Server):
        @contextmanager
        def capture_signals(self):
            # A supervisor-requested shutdown is successful service retirement,
            # not uvicorn's CLI signal replay (which reports a killed process).
            originals = {sig: signal.signal(sig, self.handle_exit)
                         for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                yield
            finally:
                for sig, handler in originals.items():
                    signal.signal(sig, handler)

    UIApiServer(uvicorn.Config(app, host=args.host, port=args.port, access_log=False,
                              proxy_headers=False, timeout_graceful_shutdown=1)).run()


if __name__ == "__main__":
    main()
