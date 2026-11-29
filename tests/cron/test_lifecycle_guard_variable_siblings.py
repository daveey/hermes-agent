"""Scalar command candidates are siblings, not recursive execution depth."""
import shlex

import pytest

from cron.lifecycle_guard import scan_gateway_lifecycle


@pytest.mark.parametrize('count', [4, 8, 16])
def test_variable_command_siblings_do_not_spend_nesting_depth(tmp_path, count):
    script = tmp_path / 'reader'
    script.write_text('#!/bin/sh\nprintf ok\n')
    command = f'P={shlex.quote(str(script))}; ' + '; '.join(
        f'timeout 30 $P -m sqlite3 db "select value from rows where id=\'{i}\';"'
        for i in range(count)
    )
    assert scan_gateway_lifecycle(command, cwd=str(tmp_path)) == (False, None)


@pytest.mark.parametrize('position', range(8))
def test_every_sibling_still_scanned(tmp_path, position):
    safe = tmp_path / 'reader'
    safe.write_text('#!/bin/sh\nprintf ok\n')
    unsafe = tmp_path / 'unsafe'
    unsafe.write_text('#!/bin/sh\nhermes gateway restart\n')
    commands = [f'P{i}={shlex.quote(str(unsafe if i == position else safe))}; '
                f'$P{i} "id={i}"' for i in range(8)]
    assert scan_gateway_lifecycle('; '.join(commands), cwd=str(tmp_path)) == (True, None)


def test_binding_discovered_in_script_revisits_existing_sink(tmp_path):
    script = tmp_path / 'bindings'
    script.write_text('Q="hermes gateway restart"\n')
    command = f'P={shlex.quote(str(script))}; $Q; $P "id=1"'
    assert scan_gateway_lifecycle(command, cwd=str(tmp_path)) == (True, None)


def test_actual_nested_script_depth_still_refused(tmp_path):
    for i in range(12):
        (tmp_path / f's{i}').write_text(f'#!/bin/sh\n./s{i + 1}\n')
    result = scan_gateway_lifecycle('P=./s0; $P', cwd=str(tmp_path))
    assert result[0]
    assert 'depth' in result[1]


def test_variable_batch_retains_aggregate_budget(tmp_path, monkeypatch):
    from cron import lifecycle_guard as guard

    monkeypatch.setattr(guard, '_MAX_LIFECYCLE_SCAN_BYTES', 1500)
    command = 'P=printf; ' + '; '.join(f'$P "id={i} ' + 'x' * 90 + '"' for i in range(8))
    result = guard.scan_gateway_lifecycle(command, cwd=str(tmp_path))
    assert result[0]
    assert 'budget' in result[1] or 'byte' in result[1]
