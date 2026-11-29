"""Absent historical observation preserves narrow internal legacy call seams.

These are call-shape compatibility controls, not new authority tests. Wrappers
forward into the real implementation and retain all rollback/private assertions.
"""
from __future__ import annotations

import pytest

from hermes_cli import kanban_release_assemble as assemble, kanban_release_prepared as prepared
from tests.hermes_cli import test_owner_release_prepared as helpers

board = helpers.board
proof = helpers.proof
assembly = helpers.assembly


@pytest.mark.parametrize('seam', ['observe', 'compose', 'admission', 'validate'])
@pytest.mark.parametrize('explicit_none', [False, True])
def test_none_observation_preserves_narrow_legacy_call_shapes(assembly, monkeypatch, seam, explicit_none):
    calls = []
    if seam == 'observe':
        actual = prepared._observe

        def observe(conn, proof, delivery):
            calls.append(seam)
            return actual(conn, proof, delivery)

        monkeypatch.setattr(prepared, '_observe', observe)
    elif seam == 'compose':
        actual = assemble._compose

        def compose(conn, proof, delivery):
            calls.append(seam)
            return actual(conn, proof, delivery)

        monkeypatch.setattr(assemble, '_compose', compose)
    elif seam == 'admission':
        actual = assemble._Admission.__init__

        def admission(self, conn, proof, delivery):
            calls.append(seam)
            actual(self, conn, proof, delivery)

        # Keep the exact class: downstream private admission uses type identity.
        monkeypatch.setattr(assemble._Admission, '__init__', admission)
    else:
        actual = assemble._validate

        def validate(conn, proof, delivery):
            calls.append(seam)
            return actual(conn, proof, delivery)

        monkeypatch.setattr(assemble, '_validate', validate)
    before = helpers.snapshot(assembly)
    result = (prepared.prepare(assembly.conn, assembly.proof, delivery_uid='delivery-1', comment_observation=None)
              if explicit_none else prepared.prepare(assembly.conn, assembly.proof, delivery_uid='delivery-1'))
    assert result is not None and result['version'] == 1
    assert result['application']['result']['outcome'] == 'released'
    assert calls == [seam]
    assert helpers.snapshot(assembly) == before
