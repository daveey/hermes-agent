"""Explicit selected physical routing beside an unchanged rollback index.

This partitions the existing SessionStore, not its authority or FIFO. A sealed
source remains read-only evidence; no missing physical row is reconstructed.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import ExitStack, contextmanager
import json
from types import MappingProxyType
from typing import Any, Mapping

from persistence.aurora.coordination_cp.transaction import Owner

from persistence.aurora.coordination_cp import origin_baseline, origin_source
from persistence.core.errors import AuthorityRefusal


def _refuse():
    raise AuthorityRefusal('owner_mismatch', field='selected_routing_assembly')


@contextmanager
def open_selected_routing(config):
    """Explicit installed selection; observe existing custody, never provision it.

    The runner owns this context until quiesced storage shutdown. Empty config
    performs no source or physical-store I/O. An invalid selection fails closed.
    """
    spec = config.selected_routing
    if spec == []:
        yield None
        return
    if type(spec) is not list or not 0 < len(spec) <= 1000 or config.multiplex_profiles:
        _refuse()
    routes = []
    for row in spec:
        if type(row) is not dict or row.keys() != {'session_id', 'session_key', 'source_epoch'}:
            _refuse()
        routes.append(SelectedRoute(**row))
    from persistence_assembly import open_persistence, profile_scope
    from persistence.migrations.retained_coordination import RetainedCoordinationSource
    from hermes_constants import get_default_hermes_root
    scope = profile_scope()
    with ExitStack() as stack:
        physical = open_persistence(scope, physical=True)
        stack.callback(physical.close)
        owner = Owner.existing(get_default_hermes_root(home=scope.profile_dir), scope)
        source = RetainedCoordinationSource(scope.profile_dir, read_only=True)
        stack.callback(source.close)
        selection = SelectedRouting(persistence=physical, epoch=physical.runtime.current_epoch(),
            source=source, owner=owner, routes=routes, routing_scope=str(config.sessions_dir.resolve()))
        selection.load()
        yield selection


@dataclass(frozen=True)
class SelectedRoute:
    session_id: str
    session_key: str
    source_epoch: int


@dataclass(frozen=True, init=False)
class SelectedRouting:
    """One immutable, caller-owned physical store/epoch and explicit source set.

    Construct before SessionStore loads. Ownership is never inferred from an
    absent row, a failed read, an ambient profile or a descendant identity.
    """

    persistence: Any
    epoch: int
    source: Any
    owner: Owner
    routing_scope: str
    routes: tuple[SelectedRoute, ...]
    selected: Mapping[str, str]
    by_key: Mapping[str, str]

    def __init__(self, *, persistence, epoch, source, owner, routes, routing_scope):
        routes = tuple(routes)
        if (type(epoch) is not int or not 0 < epoch < 2**63 or not 0 < len(routes) <= 1000
                or any(not isinstance(route, SelectedRoute) for route in routes)):
            _refuse()
        selected = {route.session_id: route.session_key for route in routes}
        if (len(selected) != len(routes) or len(set(selected.values())) != len(routes)
                or any(not isinstance(value, str) or not value or '\x00' in value or len(value) > 1024
                       for pair in selected.items() for value in pair)):
            _refuse()
        for name, value in dict(persistence=persistence, epoch=epoch, source=source,
                owner=owner, routing_scope=routing_scope, routes=routes,
                selected=MappingProxyType(selected),
                by_key=MappingProxyType({key: sid for sid, key in selected.items()})).items():
            object.__setattr__(self, name, value)
        # Reject a writable or foreign source at construction, before any route
        # can be installed. Each subsequent use rechecks its durable fences.
        self._shadows()

    def _shadows(self):
        from persistence.migrations.retained_coordination import RetainedCoordinationSource
        if not isinstance(self.source, RetainedCoordinationSource) or not self.source.read_only:
            _refuse()
        shadows = {}
        for route in self.routes:
            if type(route.source_epoch) is not int or not 0 < route.source_epoch < 2**63:
                _refuse()
            frozen = origin_source.read(self.source, self.owner, route.session_id, route.source_epoch)
            rows = frozen.rows()['routing']
            if (len(rows) != 1 or rows[0]['scope'] != self.routing_scope
                    or rows[0]['session_key'] != route.session_key):
                _refuse()
            shadows[route.session_key] = rows[0]
        return shadows

    def owns(self, key, data=None):
        """Aliases in caller data are refusals, never local fallback candidates."""
        sid = data.get('session_id') if isinstance(data, dict) else None
        if key in self.by_key:
            if data is not None and (sid != self.by_key[key] or data.get('session_key') != key):
                _refuse()
            return True
        if sid in self.selected:
            _refuse()
        return False

    def load(self):
        shadows = self._shadows()
        # The retained read checks current marker/receipt/target provenance with
        # the explicitly supplied source. Warm identity grants no claim guard.
        for sid, key in self.selected.items():
            view = self.persistence.bindings.retained_origin_view(sid, epoch=self.epoch, source=self.source)
            if view is None or view.binding.session_id != sid or view.binding.route != key:
                _refuse()
        rows = self.persistence.routing.load_routing_entries(routing_scope=self.routing_scope)
        selected = {}
        for key, raw in rows.items():
            data = json.loads(raw)
            if self.owns(key, data):
                origin_baseline.validate_routes([shadows[key]], [dict(shadows[key], entry_json=raw)])
                selected[key] = raw
        if set(selected) != set(self.by_key):
            # Explicit selection is not permission to restore a deleted row.
            _refuse()
        return selected

    def replace(self, local_routing, data):
        shadows = self._shadows()
        physical, local = {}, {}
        for key, raw in data.items():
            if self.owns(key, json.loads(raw)):
                origin_baseline.validate_routes([shadows[key]], [dict(shadows[key], entry_json=raw)])
                physical[key] = raw
            else:
                local[key] = raw
        # Both DELETE and INSERT in the local full-index transaction must see
        # the exact frozen bytes, not the serializer's live physical copy.
        local.update({key: row['entry_json'] for key, row in shadows.items()})
        retired = self.persistence.routing.replace_selected_routing_entries(physical,
            selected=dict(self.selected), epoch=self.epoch, routing_scope=self.routing_scope)
        return retired | local_routing.replace_routing_entries(local, routing_scope=self.routing_scope)

    def upsert(self, key, raw):
        self.owns(key, json.loads(raw))
        shadows = self._shadows()
        origin_baseline.validate_routes([shadows[key]], [dict(shadows[key], entry_json=raw)])
        retired = self.persistence.routing.replace_selected_routing_entries({key: raw},
            selected={self.by_key[key]: key}, epoch=self.epoch, routing_scope=self.routing_scope)
        if retired:
            _refuse()
