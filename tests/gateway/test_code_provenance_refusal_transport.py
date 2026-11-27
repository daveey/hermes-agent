"""Authorized isolated authenticated socket only; never an actual-root probe."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_provenance_client as client
from tests.gateway import test_code_provenance_control as helpers

ledger = helpers.ledger
runtime = helpers.runtime
pytestmark = pytest.mark.platforms('linux', 'macos')


def evidence_helper():
    path = Path(__file__).parent / 'fixtures/refusal_capture_once.py'
    spec = importlib.util.spec_from_file_location('frozen_refusal_capture_once', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('legacy', [False, True])
def test_same_main_helper_preserves_incomplete_once_no_pages_or_retry(runtime, monkeypatch, tmp_path, legacy):
    workers, requests = [], []
    def fail(**kwargs):
        workers.append(threading.current_thread())
        if legacy:
            raise ValueError('module_metadata_unavailable')
        inv._module_filename(object(), deadline=None, budget=[0])
    monkeypatch.setattr(ca, 'diagnostic_snapshot', fail)
    helper = evidence_helper()
    async def scenario():
        server, control, params = await helpers.start(runtime)
        handler = server.private_handlers['code-provenance']
        def counted(params, peer):
            requests.append(params)
            return handler(params, peer)
        server.private_handlers['code-provenance'] = counted
        output = tmp_path / 'summary.jsonl'
        expected = tmp_path / 'expected.json'
        expected.write_text(json.dumps(params['expected']))
        def query(home, request, *, timeout):
            assert output.exists() and output.read_bytes() == b''
            assert timeout == 5
            return client.query(home, request, timeout=timeout)
        try:
            result = await asyncio.to_thread(helper.capture_once, runtime[0], params['expected'], output, query_fn=query)
            assert result['complete'] is False and result['error'] == 'module_metadata_unavailable'
            if legacy:
                assert 'metadata_refusal' not in result
            else:
                assert result['metadata_refusal'] == {'schema': 1, 'reason': 'module_type'}
            assert helpers.capture_result({k: v for k, v in result.items() if k != 'metadata_refusal'}) == {
                'purpose': 'diagnostic_only', 'complete': False, 'error': 'module_metadata_unavailable'}
            assert [json.loads(line) for line in output.read_text().splitlines()] == [
                {'schema': 1, 'kind': 'summary', 'response': result}]
            assert len(requests) == 1 and requests[0] == params
            with pytest.raises(FileExistsError):
                await asyncio.to_thread(helper.capture_once, runtime[0], params['expected'], output, query_fn=query)
            assert len(requests) == 1
            cli_output = tmp_path / 'cli.jsonl'
            launcher = Path(__file__).parent / 'fixtures/refusal_capture_cli.py'
            command = [sys.executable, '-I', '-B', str(launcher), str(Path(__file__).resolve().parents[2]),
                       '--home', str(runtime[0]), '--expected-json', str(expected), '--output', str(cli_output)]
            env = {'PATH': os.defpath, 'HOME': str(tmp_path), 'HERMES_HOME': str(runtime[0]),
                   'TMPDIR': str(tmp_path), 'LANG': 'C.UTF-8'}
            process = await asyncio.to_thread(subprocess.run, command, env=env, cwd=tmp_path,
                                             capture_output=True, text=True, timeout=10)
            assert process.returncode == 0, process.stderr
            lines = [json.loads(line) for line in cli_output.read_text().splitlines()]
            assert len(lines) == 1 and lines[0]['response']['complete'] is False
            # CLI 0 means preserved evidence, explicitly NOT acceptance/recovery.
            assert lines[0]['response']['error'] == 'module_metadata_unavailable'
            assert lines[0]['response'].get('metadata_refusal') == result.get('metadata_refusal')
            assert len(requests) == 2 and all(r == params for r in requests)
            assert not control._snapshots
        finally:
            for worker in workers:
                await asyncio.to_thread(worker.join, 3)
                assert not worker.is_alive()
            await server.stop()
    asyncio.run(scenario())


def test_evidence_io_failure_propagates_without_recapture(tmp_path):
    helper = evidence_helper()
    calls = []
    def query(*args, **kwargs):
        calls.append(kwargs)
        raise OSError('fixture I/O failure')
    with pytest.raises(OSError, match='fixture I/O failure'):
        helper.capture_once(tmp_path, {}, tmp_path / 'failed.jsonl', query_fn=query)
    assert calls == [{'timeout': 5}]
