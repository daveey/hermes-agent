"""Aurora backend for the persistence contracts: a thin typed adapter over the Hermes control plane's HTTP routes.

Serves session create/get/list/count/update and transcript append/read; every other verb refuses with
``persistence.CapabilityUnsupported``. Owns no local state. Only ``persistence_assembly`` names this package.
"""

from __future__ import annotations

from ._backend import CAPABILITIES, AuroraBackend, AuroraStorageHealth, AuroraStore
from ._transport import AuroraTransport

__all__ = ["CAPABILITIES", "AuroraBackend", "AuroraStorageHealth", "AuroraStore", "AuroraTransport"]
