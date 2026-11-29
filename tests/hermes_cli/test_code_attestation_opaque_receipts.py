"""Actual audited receipts remain identical across opaque diagnostic inventory."""
import pytest

from tests.hermes_cli.test_code_attestation_deps import run


@pytest.mark.platforms('linux')
def test_real_receipts_survive_opaque_capture_and_module_replacement(tmp_path, record_property):
    result = run(tmp_path, r'''
        import time, types
        from hermes_cli import code_attestation_inventory as inv
        from hermes_cli import code_attestation_snapshot as projection
        # A bounded reference-cut fixture, not fabricated receipt containers.
        cut = {}
        inv.sys = types.SimpleNamespace(modules=cut)
        projection.snapshot(a, deadline=time.monotonic() + 2)
        a.install_stdlib_generators()
        p = pathlib.Path('plugin').resolve(); p.mkdir()
        source = b'import dataclasses\n@dataclasses.dataclass\nclass Point:\n    x: int\n'
        f = p / 'entry.py'; f.write_bytes(source)
        a.register_component_root('reviewed', p, 'plugin',
            digests={'entry.py': hashlib.sha256(source).hexdigest()})
        ns = {}; exec(compile(source, str(f), 'exec'), ns)
        assert ns['Point'](17).x == 17
        dist('preserved', {'preserved.py': b'import ctypes, collections\n'
            b'LIBC = ctypes.CDLL(None)\nPair = collections.namedtuple("Pair", "x y")\n'})
        assert a.register_dependency_environment(SITE)
        site.addsitedir(str(SITE))
        import preserved
        assert preserved.Pair(1, 2).y == 2
        rogue = pathlib.Path('home/plugins/rogue.py').resolve()
        rogue.parent.mkdir(parents=True, exist_ok=True)
        rogue.write_text('VALUE = 3\n')
        exec(compile(rogue.read_bytes(), str(rogue), 'exec'), {})
        exec(compile('VALUE = 9', '<opaque-receipt-unknown>', 'exec'), {})
        module = types.ModuleType('retained_rogue'); module.__file__ = str(rogue)
        cut['retained_rogue'] = module
        # Establish real ordinary module history, then delete and replace the
        # live binding. Neither the filename nor new opaque value grants trust.
        inv.inventory_modules(a)
        del cut['retained_rogue']
        cut['retained_rogue'] = object()
        a._settle()
        def receipts():
            return {'units': a.executed_units(), 'deps': a.dependency_receipts(),
                    'seed': a.trusted_bootstrap_seed(),
                    'blocking': sorted(a._blocking_unknowns),
                    'extension': sorted(a._extension_unknowns), 'raw': sorted(a._unknown)}
        before = receipts()
        retained = tuple(a._modules.items())
        first = projection.snapshot(a, deadline=time.monotonic() + 2)
        after = receipts()
        assert before['units'] == after['units']
        assert before['deps'] == after['deps']
        assert before['seed'] == after['seed']
        assert before['extension'] == after['extension']
        assert set(after['raw']) - set(before['raw']) == {'opaque-module:1'}
        assert set(after['blocking']) - set(before['blocking']) == {'opaque-module:1'}
        assert tuple(a._modules.items()) == retained
        assert first.inventory.retained_opaque_bindings == 1
        assert b'"opaque-module:1"' in first.sections['quiet_blocking']
        assert b'"opaque-module:1"' not in first.sections['quiet_extension']
        generation = a.generation()
        cut.clear()
        second = projection.snapshot(a, deadline=time.monotonic() + 2)
        assert receipts() == after
        assert a.generation() == generation
        assert first.sections['executed_units'] == second.sections['executed_units']
        assert first.sections['producers'] == second.sections['producers']
        assert first.sections['dependencies'] == second.sections['dependencies']
        print(json.dumps({'before': before, 'after': after,
                          'retained': len(retained), 'opaque': first.inventory.retained_opaque_bindings}))
    ''')
    import json
    record_property('actual_receipt_comparison', json.dumps(result, sort_keys=True))
    before = result['before']
    assert any(u.get('generator') == 'dataclasses._FuncBuilder.add_fns_to_class' for u in before['units'])
    assert any(u.get('component') == 'reviewed' and 'generator' not in u for u in before['units'])
    assert any(u.get('kind') == 'source' for u in before['deps']['units'])
    assert any(u.get('kind') == 'generated' for u in before['deps']['units'])
    assert {'name': None, 'caller_component': 'dependency:preserved-1.0'} in before['deps']['native_loads']
    assert before['seed']
    assert 'unrooted-exec:<opaque-receipt-unknown>' in before['raw']
    assert 'prehook-unrooted:__main__' in before['blocking']
    assert any(r.startswith('unrooted-exec:') and 'rogue.py' in r for r in before['extension'])
    assert any(r.startswith('unrooted-module:') and 'retained_rogue' in r for r in before['extension'])
    assert result['retained'] and result['opaque'] == 1
