"""Exercise CLI confirmation with a real DEVNULL stdin and a parity-test store."""
import sys

from tests.fixtures.pytest_process import run_fixture


def probe():
    from hermes_cli import main as cli

    sys.argv = ["hermes", "sessions", "delete", "s-old"]
    exit_code = 0
    try:
        cli.main()
    except SystemExit as exc:
        exit_code = exc.code
    assert exit_code == 1, f"unattended confirmation returned {exit_code!r}"


if __name__ == "__main__":
    raise SystemExit(run_fixture(probe))
