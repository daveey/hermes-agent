"""Gateway preparation of explicitly reconciled, non-original local origins.

This is a normal local restore branch, not an exception fallback or a dispatcher.
No publication, policy inference, adoption or remote epoch allocation occurs here.
"""
from dataclasses import asdict

from gateway.session import SessionEntry
from gateway.session_persistence import authority_persistence
from gateway.session_store_binding import epoch_for, is_selected, selected_routing
from persistence.core.errors import AuthorityRefusal


def prepare(authority, sid):
    store = authority_persistence(authority, sid)
    read = getattr(store.bindings, 'retained_origin', None)
    if read is None:
        return None
    selection = selected_routing(authority) if is_selected(authority, sid) else None
    kwargs = {'source': selection.source} if selection is not None else {}
    retained = read(sid, epoch=epoch_for(authority, sid), **kwargs)
    if retained is None:
        if selection is not None:
            raise AuthorityRefusal('owner_mismatch', field='selected_retained_origin')
        return None
    binding = retained.binding
    from gateway.session_local_recovery import local_source
    source = local_source(authority, sid, binding.principal_id)
    sessions = authority.runner.session_store
    route = sessions._generate_session_key(source)
    if selection is not None:
        import json
        entry = SessionEntry.from_dict(json.loads(selection.load()[route]))
    else:
        entry = SessionEntry.from_dict(binding.entry)
    if (binding.route != route or entry.session_key != route or entry.session_id != sid
            or entry.origin is None or entry.origin.to_dict() != source.to_dict()):
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_identity')
    # One home/store must own routing AND authority. In particular an authority-only
    # physical handle may not be combined with a rolled-back SessionStore.
    routing_owner = getattr(sessions, '_routing_persistence_for_key', None)
    routing = routing_owner(route) if routing_owner is not None else sessions._routing_persistence
    for handle in (sessions._persistence_for_key(route), routing):
        if handle is None or not store.serves_same_store(handle):
            raise AuthorityRefusal('owner_mismatch', field='retained_origin_assembly')
    receipt = asdict(binding)
    receipt['lineage'] = list(binding.lineage)
    receipt['_retained_origin'] = True  # ephemeral provenance; never persisted as a new receipt
    receipt['_retained_guard'] = dict(revisions=retained.observation.revisions,
        **retained.observation.runtime_revisions)
    return receipt, source, route, entry, retained.policy


def restore_if_selected(authority, sid):
    prepared = prepare(authority, sid)
    if prepared is None:
        return False
    from gateway.session_local_recovery import publish_local_session
    publish_local_session(authority, sid, prepared)
    return True

def warm_target(authority, sid):
    """Read a live retained target without cold mounting or publishing a future claim guard."""
    live = authority.sessions[sid]
    if not live.retained_origin:
        raise AuthorityRefusal('owner_mismatch', field='retained_origin_view')
    store = authority_persistence(authority, sid)
    selection = selected_routing(authority) if is_selected(authority, sid) else None
    kwargs = {'source': selection.source} if selection is not None else {}
    view = store.bindings.retained_origin_view(sid, epoch=epoch_for(authority, sid), **kwargs)
    binding = view.binding
    from gateway.session_local_recovery import local_adapter, local_source
    source = local_source(authority, sid, binding.principal_id)
    sessions = authority.runner.session_store
    route = sessions._generate_session_key(source)
    adapter = local_adapter(authority)
    if (binding.session_id != sid or binding.current_target != sid
            or binding.route != route or live.route != route
            or live.source.to_dict() != source.to_dict()
            or not adapter.authorize_source(live.source)
            or adapter.policies.get(source.chat_id) != view.policy):
        raise AuthorityRefusal('owner_mismatch', field='retained_origin_view')
    routing_owner = getattr(sessions, '_routing_persistence_for_key', None)
    routing = routing_owner(route) if routing_owner is not None else sessions._routing_persistence
    for handle in (sessions._persistence_for_key(route), routing):
        if handle is None or not store.serves_same_store(handle):
            raise AuthorityRefusal('owner_mismatch', field='retained_origin_assembly')
    return binding.current_target


def require_note_head(live, first):
    """Retained origins support deterministic always-note producers, never a typed turn.

    Viewers and parent-resume descriptors can turn ordinary completions into model
    work. Do not use noted_completion() as a guarantee that execution stays a note.
    The normal automation authorization and head-fenced FIFO claim still follow.
    """
    if not getattr(live, 'retained_origin', False):
        return False
    from gateway.session_completion_notes import _ALWAYS_NOTED, _noted_descriptor, _producer
    descriptor = _noted_descriptor(first)
    if (descriptor is None or _producer(descriptor['identity']) not in _ALWAYS_NOTED
            or descriptor.get('wakes_parent') or descriptor.get('resumes_parent')
            or getattr(live, 'retained_origin_guard', None) is None
            or live.pending_reasoning is not None or live.pending_workspace is not None):
        raise AuthorityRefusal('permission_denied', field='retained_origin_note_only')
    return True
