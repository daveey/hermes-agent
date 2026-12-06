"""In-memory reference implementation of the message (transcript) capability (test fixture).

Registered onto every assembled ``InMemoryBackend`` as the ``messages`` attribute. The storage layout and the row codecs live in ``transcript_store``; the verbs are split by topic over the mixins below, all reading the same scope namespace, so cross-scope leakage is structurally impossible. The turn and projection policy comes from ``_turn_policy`` only.
"""

from __future__ import annotations

from ..backend import register_repository
from .messages_compact import MessageCompactMixin
from .messages_reads import MessageReadsMixin
from .messages_turns import MessageTurnsMixin
from .messages_writes import MessageWritesMixin
from .session_events import SessionEventsMixin
from .stored_reads import StoredReadsMixin

__all__ = ["InMemoryMessageRepository"]


class InMemoryMessageRepository(MessageWritesMixin, MessageCompactMixin, MessageReadsMixin, MessageTurnsMixin, StoredReadsMixin,
                             SessionEventsMixin):
    """See the ``persistence.conversation.messages`` protocol for the contract each method implements."""

    def original_messages(self):
        # This semantic reference has no original SQL storage cells. Returning
        # reconstructed NewMessage values would falsely attest raw-source parity.
        from persistence.core.errors import CapabilityUnsupported

        raise CapabilityUnsupported("in_memory:original-messages")


register_repository("messages", InMemoryMessageRepository)
