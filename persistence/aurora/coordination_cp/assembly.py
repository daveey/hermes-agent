"""Physical-owner repository assembly; no local store or identity creation.

The owner is resolved from the requested home, never the process launch home.
Readers construct the same repositories without allocating a runtime epoch.
"""
from __future__ import annotations

from dataclasses import replace

from hermes_constants import get_default_hermes_root

from .._base import Context
from .bindings import CPBindings
from .._bindings import AuroraBindings
from .coordination import CPCoordination
from .domain_transaction import DomainTransaction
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
from .receipt_storage import ReceiptStorage
from .snapshots import Snapshots
from .transaction import CoordinationClient, GraphTransaction, Owner
from .transport import PhysicalTransport
from .workers import CPWorkerExecutions
from .usage import PhysicalUsage
from .usage_order import UsageOrder


class PhysicalRepositories:
    """One immutable owner and explicitly owned transaction lifetimes."""

    def __init__(self, transport, scope, *, read_only: bool, turn_leases) -> None:
        root = get_default_hermes_root(home=scope.profile_dir)
        self.owner = Owner.existing(root, scope)
        transport = PhysicalTransport(transport, self.owner)
        self.context = Context(transport, scope, read_only, turn_leases=turn_leases,
                               coordination_owner=self.owner, usage_order=UsageOrder())
        client = CoordinationClient(transport, self.owner, receipts=ReceiptStorage(Snapshots(transport)))
        graph = GraphTransaction(client, read_only=read_only, preserve_epoch=True, paginated=True)
        profile = ProfileTransaction(client, read_only=read_only, preserve_epoch=True, paginated=True)
        self._graph, self._profile = graph, profile
        self._ledger = DomainTransaction(profile, 'ledger')
        self._gateway = DomainTransaction(profile, 'gateway')
        hosted = HostedGraphTransaction(client, read_only=read_only, preserve_epoch=True)
        placement = HostedPlacementTransaction(client, placement='profile', read_only=read_only)
        shared = HostedPlacementTransaction(client, placement='shared', read_only=read_only)
        transfer = HostedTransferTransaction(client, read_only=read_only, preserve_epoch=True)
        self._hosted, self._shared, self._transfer = hosted, shared, transfer
        attachments = HostedAttachmentTransaction(client, placement='profile', read_only=read_only)
        shared_attachments = HostedAttachmentTransaction(client, placement='shared', read_only=read_only)
        metadata = CPMetadata(client, read_only=read_only)
        self._handles = (graph, profile, hosted, placement, shared, transfer,
                         attachments, shared_attachments, metadata, transport)
        self.repositories = {
            'usage': PhysicalUsage(self.context),
            'state_meta': metadata,
            'coordination': CPCoordination(profile, self.context, ledger=self._ledger, gateway=self._gateway),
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

    def bind(self, scope, *, relational_receipts=False, remote_ctx: Context | None = None):
        """Keep handle labels local while sharing owner, transactions and queue."""
        if (
            not relational_receipts
            and remote_ctx is None
            and scope == self.context.scope
            and scope.name == self.context.scope.name
        ):
            return self.context, self.repositories
        ctx = replace(self.context, scope=scope, relational_receipts=relational_receipts)
        repositories = {**self.repositories,
            'usage': PhysicalUsage(ctx),
            'coordination': CPCoordination(
                self._profile,
                ctx,
                ledger=self._ledger,
                gateway=self._gateway,
                remote_ctx=remote_ctx,
            ),
            'bindings': (AuroraBindings if relational_receipts and remote_ctx is not None else CPBindings)(
                self._graph,
                ctx,
                session_ctx=remote_ctx,
            ),
            'worker_executions': CPWorkerExecutions(self._graph, remote_ctx=remote_ctx),
            'hosted_rooms': CPHostedRooms(self._hosted, self._shared, self._transfer, remote_ctx=remote_ctx),
        }
        return ctx, repositories

    def close(self) -> None:
        for handle in self._handles:
            handle.close()
