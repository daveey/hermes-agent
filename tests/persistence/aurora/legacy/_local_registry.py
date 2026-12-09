"""Registry of all host-local Aurora coordination repositories.

Maps each ``PersistenceStore`` repository attribute served locally by ``aurora-coordination.db``
to its repository class (each constructed with ``cls(local: LocalCoordination)``).
"""
from __future__ import annotations

from tests.persistence.aurora.legacy._bindings import AuroraBindings
from tests.persistence.aurora.legacy._coordination import AuroraCoordination
from tests.persistence.aurora.legacy._hosted_rooms import AuroraHostedRoomAttachments, AuroraHostedRoomDriver, AuroraHostedRoomPeers, AuroraHostedRoomPolicy, AuroraHostedRoomReplicas, AuroraHostedRooms
from tests.persistence.aurora.legacy._local import AuroraStateMeta
from tests.persistence.aurora.legacy._profile_identity import AuroraProfileIdentity
from tests.persistence.aurora.legacy._routing import AuroraRouting
from tests.persistence.aurora.legacy._worker_executions import AuroraWorkerExecutions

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
