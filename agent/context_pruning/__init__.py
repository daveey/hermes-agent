"""Model-directed compression integration.

``runtime`` owns live-turn boundaries, append-only persistence while an edit is
pending, and the accepted edit's archive/CAS commit. The transactional edit
algorithm remains in ``agent.context_self_prune``.
"""

__all__: list[str] = []
