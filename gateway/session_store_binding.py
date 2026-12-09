"""Explicit per-session store/epoch pairs within the existing gateway authority.

No ambient store switch, epoch translation, discovery or second FIFO. Selection is
caller-owned and immutable, and must already own the SessionStore's routing.
"""
from dataclasses import dataclass
from typing import Any

from persistence.core.errors import AuthorityRefusal


@dataclass(frozen=True)
class StoreBinding:
    persistence: Any
    epoch: int


def selected_routing(authority):
    return getattr(authority, '_selected_routing', None)


def is_selected(authority, session_id):
    selection = selected_routing(authority)
    return selection is not None and session_id in selection.selected


def validate_selection(runner, persistence, selection):
    if selection is None:
        return
    from gateway.session_selected_routing import SelectedRouting
    if (not isinstance(selection, SelectedRouting)
            or getattr(runner.session_store, '_selected_routing', None) is not selection
            or selection.persistence.scope.hermes_home_key != persistence.scope.hermes_home_key
            or selection.persistence.serves_same_store(persistence)):
        raise AuthorityRefusal('owner_mismatch', field='selected_authority_assembly')
    selection._shadows()  # current source fences, not a cached constructor verdict


def for_session(authority, session_id):
    selection = selected_routing(authority)
    if selection is not None and session_id in selection.selected:
        return StoreBinding(selection.persistence, selection.epoch)
    return StoreBinding(authority.persistence, authority.epoch)


def for_admission(authority, admission_id):
    """Cold id-only lookup: read every candidate before selecting; never probe by writing.

    An unavailable candidate or duplicate ID is ambiguous. The target must belong
    to that exact store even when an unselected shadow has the same session ID.
    This does not depend on the waiter index (removed before terminal cleanup).
    """
    selection = selected_routing(authority)
    default = StoreBinding(authority.persistence, authority.epoch)
    if selection is None:
        return default
    candidates = (default, StoreBinding(selection.persistence, selection.epoch))
    found = []
    for binding in candidates:
        repository = binding.persistence.admissions
        # Rollback's legacy global CP GET can observe physical rows too. Use
        # the explicit label-only read when that repository exposes it.
        read = getattr(repository, 'get_label', repository.get) if binding is default else repository.get
        row = read(admission_id=admission_id)
        if row is not None:
            found.append((binding, row.target_session_id))
    if len(found) != 1:
        raise AuthorityRefusal('admission_conflict' if found else 'not_found', field='admission_id')
    binding, sid = found[0]
    expected = for_session(authority, sid)
    if binding.persistence is not expected.persistence or binding.epoch != expected.epoch:
        raise AuthorityRefusal('owner_mismatch', field='admission_id')
    return binding


def epoch_for(authority, session_id):
    selection = selected_routing(authority)
    if selection is not None and session_id in selection.selected:
        return selection.epoch
    return authority.epoch


def require_unselected(authority, session_id):
    """Selected retained origins are deterministic notes, not general mutation targets."""
    if is_selected(authority, session_id):
        raise AuthorityRefusal('permission_denied', field='retained_origin_note_only')


def release_media(authority, admission_id, *, session_id=None):
    """Selected note admissions cannot own media; never run the whole-owner sweep."""
    if selected_routing(authority) is None or (session_id is not None and not is_selected(authority, session_id)):
        from gateway.session_ingress_media import release_admission_media
        release_admission_media(authority.persistence, admission_id)
        return
    binding = for_admission(authority, admission_id) if session_id is None else for_session(authority, session_id)
    row = binding.persistence.admissions.get(admission_id=admission_id)
    selection = selected_routing(authority)
    if selection is not None and binding.persistence is selection.persistence:
        if row is None:
            raise AuthorityRefusal('not_found', field='admission_id')
        if not is_selected(authority, row.target_session_id) or (
                session_id is not None and row.target_session_id != session_id):
            raise AuthorityRefusal('owner_mismatch', field='admission_id')
        from session_rules.media import admission_media_references
        if admission_media_references(row.payload):
            raise AuthorityRefusal('permission_denied', field='retained_origin_note_only')
        return
    from gateway.session_ingress_media import release_admission_media
    release_admission_media(binding.persistence, admission_id)
