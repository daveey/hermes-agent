"""Digest-local reuse must not retain code or conflate constant identities."""
import gc
import weakref

from hermes_cli import code_attestation_cache as cache


def test_digest_serializes_shared_primitive_only_once(monkeypatch):
    shared = 'one-shared-string-not-a-small-interned-literal'
    value = ((shared, shared), (shared,))
    original = cache.marshal.dumps
    calls = []

    def dumps(item, version):
        calls.append(item)
        return original(item, version)

    monkeypatch.setattr(cache.marshal, 'dumps', dumps)
    cache._digest(value)
    # A bulk serializer visits the shared primitive inside one native pass;
    # it need not marshal each scalar separately to preserve sharing safety.
    assert len(calls) == 1


def test_memo_never_uses_primitive_equality_as_identity():
    # Python equality merges bool/int and signed zero, but their canonical
    # representations differ. Memoization must not conflate these values.
    assert cache._digest((True, 1)) != cache._digest((1, 1))
    assert cache._digest((0.0, -0.0)) != cache._digest((0.0, 0.0))
    assert cache._digest((slice(1), (None, 1, None))) != cache._digest(((None, 1, None),) * 2)


def test_memo_does_not_survive_a_digest_call():
    def temporary():
        code = compile('def work():\n    return 1\n', '/source.py', 'exec', dont_inherit=True)
        ref = weakref.ref(code)
        cache.code_digest(code)
        return ref

    ref = temporary()
    gc.collect()
    assert ref() is None


def test_many_temporary_field_tuples_do_not_alias():
    # Each CodeType creates temporary field tuples while hashing. Holding the
    # original identity object matters: id-only memo entries could accidentally
    # certify a subsequent tuple allocated at the same address.
    source = '\n'.join(f'def f{i}():\n    return {i}\n' for i in range(300))
    code = compile(source, '/many.py', 'exec', dont_inherit=True)
    expected = cache.code_digest(code)
    for _ in range(5):
        assert cache.code_digest(code.replace()) == expected
    changed = compile(source.replace('return 299', 'return 400'), '/many.py', 'exec', dont_inherit=True)
    assert cache.code_digest(changed) != expected
