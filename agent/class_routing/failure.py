"""Subscription policy refusals are terminal, even when wrapped by a native SDK."""
from agent.class_routing.policy import ModelRoutingError


def refusal(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ModelRoutingError):
            return str(error)
        error = error.__cause__ or error.__context__
    return None
