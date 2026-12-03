"""Authority boot must preserve the persistence error, including for the launch slot."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from gateway import run_runtime
from gateway.session_authorities import SessionAuthorities
from persistence import CapabilityUnsupported
from persistence_assembly import profile_scope


@pytest.mark.asyncio
@pytest.mark.parametrize("launch", [True, False], ids=["launch", "secondary"])
async def test_authority_boot_preserves_error_and_closes_reference(tmp_path, monkeypatch, launch):
    import gateway.run
    import gateway.session_authority
    import persistence_assembly

    home = tmp_path if launch else tmp_path / "profiles" / "worker"
    home.mkdir(parents=True, exist_ok=True)
    scope = profile_scope(home=home)
    reference = SimpleNamespace(scope=scope, closed=False)

    def close():
        reference.closed = True

    reference.close = close
    registry = SessionAuthorities(tmp_path)
    runner = SimpleNamespace(session_authorities=registry,
                             session_runtime_descriptor={"instance_id": "owner"})
    monkeypatch.setattr(run_runtime, "open_profile_store", lambda *args: reference)
    monkeypatch.setattr(gateway.run, "_profile_runtime_scope", lambda *args, **kw: nullcontext())
    monkeypatch.setattr(persistence_assembly, "open_persistence", lambda *args, **kw: reference)
    monkeypatch.setattr(persistence_assembly, "store_location", lambda scope: None)
    failure = CapabilityUnsupported("aurora:runtime.begin_epoch")

    async def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(gateway.session_authority, "initialize_session_authority", fail)
    with pytest.raises(CapabilityUnsupported) as caught:
        await run_runtime._build_profile_authority(runner, "default" if launch else "worker",
                                                   home, register=launch)
    assert caught.value is failure
    assert reference.closed
    assert (home in registry) is launch
