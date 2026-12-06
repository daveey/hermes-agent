"""Contract cases for the backend door the interface declares: every registered backend is a ``PersistenceBackend`` whose ``open(scope)`` returns a ``PersistenceStore`` bound to that one profile."""

from __future__ import annotations

import typing

import pytest

from persistence.core.errors import CapabilityUnsupported

from persistence.conversation.messages import MessageRepository
from persistence.core.backend import PersistenceBackend, PersistenceStore
from persistence.core.health import StorageHealth


def test_a_registered_backend_presents_the_declared_door(backend):
    # CONTRACT: the assembly reaches every backend through the declared protocol, not a test-only shape.
    assert isinstance(backend, PersistenceBackend)


def test_a_store_handle_carries_every_declared_repository(backend, scope_a):
    store = backend.open(scope_a)
    repositories = {name: hint for name, hint in typing.get_type_hints(PersistenceStore).items() if getattr(hint, "_is_protocol", False)}
    assert repositories["messages"] is MessageRepository and repositories["health"] is StorageHealth
    # CONTRACT: each repository attribute the store handle declares is present and satisfies its protocol.
    assert [name for name, protocol in repositories.items() if not isinstance(getattr(store, name, None), protocol)] == []


@pytest.mark.parametrize('repository,verb', [
    ('messages', 'original_messages'), ('usage', 'original_model_usage'),
])
def test_original_source_is_explicit_not_a_synthesized_reference_cut(backend, backend_name, scope_a, repository, verb):
    store = backend.open(scope_a)
    read = getattr(getattr(store, repository), verb)
    if backend_name == 'in_memory':
        # The semantic reference cannot attest SQL storage cells/order. Its
        # explicit capability refusal is different from a complete empty cut.
        with pytest.raises(CapabilityUnsupported, match='in_memory:original-'):
            read()
    else:
        # Provision a ready source explicitly. Observation must not initialize
        # a lazy writable backend's absent evidence as a side effect.
        store.ready()
        assert read() == ()


def test_open_binds_a_store_handle_to_one_profile(backend, scope_a, scope_b):
    store_a = backend.open(scope_a)
    store_b = backend.open(scope_b)
    # CONTRACT: the handle is a declared store handle carrying its scope and the backend's declared capabilities.
    assert isinstance(store_a, PersistenceStore)
    assert store_a.scope == scope_a
    assert store_b.scope == scope_b
    assert store_a.capabilities == backend.capabilities
    # CONTRACT: every repository of a handle acts on its own profile only.
    store_a.state_meta.set("door-key", "a")
    assert store_a.state_meta.get("door-key") == "a"
    assert store_b.state_meta.get("door-key") is None
    # CONTRACT: a second open of one profile reaches the same store.
    assert backend.open(scope_a).state_meta.get("door-key") == "a"


@pytest.mark.parametrize("verb,kwargs", [
    ("capabilities", {}),
    ("register_owner", dict(session_id="session", runtime_id="runtime", expected_revision=0,
                            expected_generation=0, expected_incarnation=None)),
    ("admit", dict(session_id="session", producer_id="producer", payload={"result": "done"})),
    ("pending", dict(credential=None)),
    ("enroll_terminal", dict(enrollment=None)),
    ("reconcile_terminal", dict(enrollment=None, receipt_id="receipt", payload=None)),
    ("get_receipt", dict(card_id="card", receipt_id="receipt")),
])
def test_local_backends_refuse_remote_completion_authority(backend, scope_a, verb, kwargs):
    store = backend.open(scope_a)
    with pytest.raises(CapabilityUnsupported, match=f"completions.{verb}"):
        getattr(store.completions, verb)(**kwargs)
