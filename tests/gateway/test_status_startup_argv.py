"""Gateway identity must not observe runpy's process-global argv mutation."""
import ast
import importlib.util
import runpy
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from gateway import status
from hermes_cli import _startup_fast


def test_startup_capture_is_an_immutable_copy(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['gateway-entry.py', 'gateway', 'run'])
    spec = importlib.util.spec_from_file_location('isolated_startup', _startup_fast.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.argv[0] = 'plugin.py'
    assert module.STARTUP_ARGV == ('gateway-entry.py', 'gateway', 'run')
    assert isinstance(module.STARTUP_ARGV, tuple)


def test_publication_uses_startup_argv_during_run_path(tmp_path, monkeypatch):
    original = (str(Path(status.__file__).parents[1] / 'hermes_cli/main.py'), 'gateway', 'run')
    monkeypatch.setattr(_startup_fast, 'STARTUP_ARGV', original)
    monkeypatch.setattr(sys, 'argv', list(original))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'home'))
    entered, release = threading.Event(), threading.Event()
    helper = tmp_path / 'helper.py'
    helper.write_text('entered.set()\nassert release.wait(10)\n')
    errors = []

    def load():
        try:
            runpy.run_path(str(helper), init_globals={'entered': entered, 'release': release})
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=load)
    worker.start()
    try:
        assert entered.wait(10)
        assert sys.argv[0] == str(helper)  # the real hazardous window is held open
        record = status._build_pid_record()
        assert record['argv'] == list(original)
        record['argv'][0] = 'mutated returned list'
        assert status._build_pid_record()['argv'] == list(original)
        status.publish_runtime_status(gateway_state='running')
        assert status.flush_runtime_status(timeout=10)
        published = status.read_runtime_status()
        assert published is not None and published['argv'] == list(original)
        status.publish_runtime_status(active_agents=0)
        assert status.flush_runtime_status(timeout=10)
        published = status.read_runtime_status()
        assert published is not None and published['argv'] == list(original)
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    assert not errors
    assert sys.argv == list(original)


def test_inline_launcher_normalization_uses_frozen_argv(monkeypatch):
    monkeypatch.setattr(_startup_fast, 'STARTUP_ARGV', ('-c', 'gateway', 'run'))
    monkeypatch.setattr(sys, 'argv', ['plugin.py', 'wrong'])
    monkeypatch.setitem(sys.modules, 'hermes_cli.main', SimpleNamespace(__file__='/core/hermes_cli/main.py'))
    assert status._record_argv() == ['/core/hermes_cli/main.py', 'gateway', 'run']


def test_gateway_entrypoints_capture_before_heavy_imports():
    root = Path(status.__file__).parents[1]
    for name, boundary in [('hermes_cli/main.py', 'hermes_cli.subcommands.cron'),
                           ('gateway/run.py', 'agent.async_utils')]:
        tree = ast.parse((root / name).read_text())
        imports = [(node.lineno, node.module) for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        startup = next(line for line, module in imports if module in ('hermes_cli._startup_fast', 'hermes_cli')
                       and any(isinstance(node, ast.ImportFrom) and node.lineno == line
                               and any(alias.name in ('STARTUP_ARGV', '_startup_fast') for alias in node.names)
                               for node in ast.walk(tree)))
        assert startup < next(line for line, module in imports if module == boundary)
