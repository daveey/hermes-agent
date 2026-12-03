"""Registry of all host-local Aurora coordination repositories.

Maps each ``PersistenceStore`` repository attribute served locally by ``aurora-coordination.db``
to its repository class (each constructed with ``cls(local: LocalCoordination)``).
"""
from __future__ import annotations

from ._bindings import AuroraBindings
from ._coordination import AuroraCoordination
from ._hosted_rooms import (
    AuroraHostedRoomAttachments,
    AuroraHostedRoomDriver,
    AuroraHostedRoomPeers,
    AuroraHostedRoomPolicy,
    AuroraHostedRoomReplicas,
    AuroraHostedRooms,
)
from ._local import AuroraStateMeta
from ._profile_identity import AuroraProfileIdentity
from ._routing import AuroraRouting
from ._worker_executions import AuroraWorkerExecutions

__all__ = ["LOCAL_SERVED"]

LOCAL_SERVED: dict[str, type] = {
    "state_meta": AuroraStateMeta,
    "bindings": AuroraBindings,
    "coordination": AuroraCoordination,
    "routing": AuroraRouting,
    "hosted_rooms": AuroraHostedRooms,
    "hosted_room_peers": AuroraHostedRoomPeers,
    "hosted_room_replicas": AuroraHostedRoomReplicas,
    "hosted_room_driver": AuroraHostedRoomDriver,
    "hosted_room_policy": AuroraHostedRoomPolicy,
    "hosted_room_attachments": AuroraHostedRoomAttachments,
    "worker_executions": AuroraWorkerExecutions,
    "profile_identity": AuroraProfileIdentity,
}
