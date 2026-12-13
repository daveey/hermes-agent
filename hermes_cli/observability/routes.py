"""Closed HTTP labels shared with Desktop through a data-only vocabulary."""
from functools import lru_cache
from importlib.resources import files
import json


@lru_cache(maxsize=1)
def route_vocabulary():
    return json.loads(files("hermes_cli.data").joinpath("http_metric_routes.json").read_text(encoding="utf-8-sig"))


def normalized_route(path: str) -> str | None:
    """Strip queries/fragments before matching; never return caller-owned text."""
    vocabulary = route_vocabulary()
    path = path.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if path in vocabulary["excluded"] or not path.startswith("/api/"):
        return None
    for route in vocabulary["exact"]:
        if path == route:
            return route
    parts = path.split("/")
    for route in vocabulary["templates"]:
        template = route.split("/")
        if len(parts) == len(template) and all(
            part == label or (label.startswith("{") and bool(part))
            for part, label in zip(parts, template)
        ):
            return route
    for family in vocabulary["plugin_families"]:
        prefix = "/api/plugins/" + family
        if path == prefix or path.startswith(prefix + "/"):
            return prefix + "/{route}"
    return "/api/plugins/{other}" if path.startswith("/api/plugins/") or path == "/api/plugins" else "/api/{other}"
