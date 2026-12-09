"""Backend-neutral creation receipt encoding and immutable binding projections."""

import json

from persistence.authority.bindings import NewSessionBinding, SessionBinding
from persistence.core.errors import AuthorityRefusal
from persistence.core.identity import SessionId


def _row_cwd(policy):
    """The sessions-row ``cwd``: the create request's ``row_cwd`` (``""`` = none) when it sent one,
    else the execution cwd. Row metadata only (workspace grouping, ``-c``, cwd restore); the
    frozen policy's ``cwd`` / ``TERMINAL_CWD`` stay where the session's tools run."""
    try:
        request = json.loads(policy.get('request_json') or '{}')
    except (TypeError, ValueError):
        request = {}
    value = request.get('row_cwd') if isinstance(request, dict) else None
    return policy['cwd'] if not isinstance(value, str) else (value or None)



def binding_record(receipt):
    """The stored receipt as a detached ``SessionBinding``; a receipt missing an identity field is
    ``storage_unavailable``."""
    try:
        lineage = receipt.get('lineage', [receipt['session_id']])
        return SessionBinding(
            profile_id=receipt['profile_id'], principal_id=receipt['principal_id'], request_id=receipt['request_id'],
            session_id=SessionId(receipt['session_id']), route=receipt['route'], entry=receipt['entry'],
            policy=receipt['policy'], lineage=tuple(SessionId(sid) for sid in lineage),
            legacy_session_id=receipt.get('legacy_session_id'))
    except (AttributeError, TypeError, KeyError) as exc:
        raise AuthorityRefusal('storage_unavailable') from exc



def receipt_of(binding):
    """The receipt dict a ``SessionBinding`` was read from (``lineage`` present unless it is the default)."""
    receipt = {'profile_id': binding.profile_id, 'principal_id': binding.principal_id,
               'request_id': binding.request_id, 'session_id': binding.session_id, 'route': binding.route,
               'entry': dict(binding.entry), 'policy': dict(binding.policy)}
    if binding.legacy_session_id is not None:
        receipt['legacy_session_id'] = binding.legacy_session_id
    if binding.lineage != (binding.session_id,):
        receipt['lineage'] = list(binding.lineage)
    return json.loads(json.dumps(receipt))



def with_adopted_compression(receipt, children):
    """*receipt* as ``adopt_untracked_compression`` commits it: *children* appended to its lineage
    and its entry moved to the last one. Pure; the caller validates the copy."""
    return dict(receipt, entry=dict(receipt['entry'], session_id=children[-1]),
                lineage=[*receipt.get('lineage', [receipt['session_id']]), *children])



def _new_receipt(binding: NewSessionBinding) -> dict:
    """The receipt dict the reservation stores (``lineage`` and ``legacy_session_id`` only when set)."""
    receipt = {"profile_id": binding.profile_id, "principal_id": binding.principal_id, "request_id": binding.request_id,
               "session_id": binding.session_id, "route": binding.route, "entry": dict(binding.entry),
               "policy": dict(binding.policy)}
    if binding.legacy_session_id is not None:
        receipt["legacy_session_id"] = binding.legacy_session_id
    if binding.lineage is not None:
        receipt["lineage"] = list(binding.lineage)
    return receipt


def _policy_target(raw):
    """Current physical target a creation receipt routes to; None for a malformed receipt, which
    then stays (its own reads already refuse it as ``storage_unavailable``) and cannot abort
    the delete of an unrelated session."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    entry = value.get('entry') if isinstance(value, dict) else None
    return entry.get('session_id') if isinstance(entry, dict) else None

