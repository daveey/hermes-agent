"""Physical-owner repository assembly; no local store or identity creation.

The owner is resolved from the requested home, never the process launch home.
Readers construct the same repositories without allocating a runtime epoch.
"""
from __future__ import annotations

from hermes_constants import get_default_hermes_root

from .._base import Context
from .bindings import CPBindings
from .coordination import CPCoordination
from .hosted_attachment_bytes import HostedAttachmentTransaction
from .hosted_attachments import CPHostedRoomAttachments
from .hosted_driver import CPHostedRoomDriver
from .hosted_graph import HostedGraphTransaction, HostedPlacementTransaction, HostedTransferTransaction
from .hosted_peers import CPHostedRoomPeers
from .hosted_policy import CPHostedRoomPolicy
from .hosted_replicas import CPHostedRoomReplicas
from .hosted_rooms import CPHostedRooms
from .metadata import CPMetadata
from .profile_graph import ProfileTransaction
from .profile_identity import CPProfileIdentity
from .routing import CPRouting
from .transaction import CoordinationClient, GraphTransaction, Owner
from .transport import PhysicalTransport
from .workers import CPWorkerExecutions
from .usage import PhysicalUsage


class PhysicalRepositories:
    """One immutable owner and explicitly owned transaction lifetimes."""

    def __init__(self, transport, scope, *, read_only: bool, turn_leases) -> None:
        root = get_default_hermes_root(home=scope.profile_dir)
        self.owner = Owner.existing(root, scope)
        transport = PhysicalTransport(transport, self.owner)
        self.context = Context(transport, scope, read_only, turn_leases=turn_leases,
                               coordination_owner=self.owner)
        client = CoordinationClient(transport, self.owner)
        graph = GraphTransaction(client, read_only=read_only, preserve_epoch=True)
        profile = ProfileTransaction(client, read_only=read_only, preserve_epoch=True)
        hosted = HostedGraphTransaction(client, read_only=read_only, preserve_epoch=True)
        placement = HostedPlacementTransaction(client, placement='profile', read_only=read_only)
        shared = HostedPlacementTransaction(client, placement='shared', read_only=read_only)
        transfer = HostedTransferTransaction(client, read_only=read_only, preserve_epoch=True)
        attachments = HostedAttachmentTransaction(client, placement='profile', read_only=read_only)
        shared_attachments = HostedAttachmentTransaction(client, placement='shared', read_only=read_only)
        metadata = CPMetadata(client, read_only=read_only)
        self._handles = (graph, profile, hosted, placement, shared, transfer,
                         attachments, shared_attachments, metadata, transport)
        self.repositories = {
            'usage': PhysicalUsage(self.context),
            'state_meta': metadata,
            'coordination': CPCoordination(profile, self.context),
            'bindings': CPBindings(graph, self.context),
            'routing': CPRouting(profile),
            'worker_executions': CPWorkerExecutions(graph),
            'profile_identity': CPProfileIdentity(profile),
            'hosted_rooms': CPHostedRooms(hosted, shared, transfer),
            'hosted_room_peers': CPHostedRoomPeers(placement, shared),
            'hosted_room_replicas': CPHostedRoomReplicas(placement, shared),
            'hosted_room_driver': CPHostedRoomDriver(placement, shared),
            'hosted_room_policy': CPHostedRoomPolicy(placement, shared),
            'hosted_room_attachments': CPHostedRoomAttachments(attachments, shared_attachments),
        }

    def close(self) -> None:
        for handle in self._handles:
            handle.close()
