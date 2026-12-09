"""Backend-neutral retained metadata key vocabulary.

Values are persisted protocol identities; backend selection never changes them.
"""

POLICY_PREFIX = 'gateway.local_policy.v1:'
API_BINDING_PREFIX = 'gateway.api.binding.v1.'
API_DECLARED_PREFIX = 'gateway.api.conversation.v1.'
LEGACY_PREFIX = 'gateway.local_legacy.v1:'
RETIRED_PREFIX = 'gateway.retired_session.v1.'
VIEWER_CLOSE_PREFIX = 'gateway.viewer_close.v1:'
BINDING_PREFIX = 'gateway.history_control.v1.'
DEFERRED_PICK_PREFIX = 'gateway.deferred_pick.v1.'
