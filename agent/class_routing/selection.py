"""Approved policy filtering and sticky provider-weighted allocation."""
from agent.class_routing.policy import CLASSES, ModelRoutingError, eligible_routes, validate_policy
from agent.class_routing.state import RoutingState


def resolve_model_route(model, provider="auto", *, config, session_id, parent_session_id=None,
                        requirements=None, excluded=(), eligible=None, state_path=None, prepare=None):
    level = model.removeprefix("class:")
    if level not in CLASSES or provider not in (None, "", "auto"):
        raise ModelRoutingError("Unknown class or non-auto class provider")
    policy = config.get("model_routing", {})
    validate_policy(policy)
    if not policy.get("enabled"):
        raise ModelRoutingError("Model class routing is disabled")
    if not isinstance(session_id, str) or not session_id:
        raise ModelRoutingError("Class routing requires a durable session identity")
    excluded = set(tuple(pair) for pair in excluded)
    # This compatibility boundary grants subscription execution only, not paid classes/fallbacks.
    routes = [route for route in eligible_routes(policy, level, requirements, excluded, eligible)
              if route["billing"] == "subscription"]
    if state_path is None:
        from hermes_constants import get_hermes_home
        state_path = get_hermes_home() / "model-routing.sqlite3"
    metadata = RoutingState(state_path).allocate(session_id, parent_session_id, level, routes,
                                                policy.get("policy_version", 1), excluded, prepare)
    return {"model": metadata["selected_model"], "provider": metadata["selected_provider"], "metadata": metadata}
