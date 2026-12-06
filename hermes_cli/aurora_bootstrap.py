"""Shared explicit physical-home bootstrap for operators and isolated launchers."""
from pathlib import Path

from hermes_constants import get_default_hermes_root
from hermes_cli.direct_cutover import canonical, configured_client, initialize, state_files


def ensure_home(home: str | Path, *, initialize_identity: bool = False,
                root_home: str | Path | None = None, evidence: str | Path | None = None) -> dict:
    """Ensure empty missing CP domains, never allocate a runtime epoch.

    Launchers propagate the existing seed install_id before this call. Existing
    SQLite needs explicitly named durable evidence; virgin runs retain an empty
    manifest locally. Call only before selecting Aurora/creating local state.
    """
    target = canonical(str(home))
    root = canonical(str(root_home if root_home is not None else get_default_hermes_root(home=target)))
    if evidence is None and state_files(target):
        raise ValueError('Existing SQLite requires explicit durable backup evidence')
    custody = Path(evidence) if evidence is not None else target / 'direct-cutover-evidence'
    return initialize(configured_client(target, root), home=str(target), root_home=str(root),
                      evidence=str(custody), allocate_epoch=False, initialize_identity=initialize_identity)
