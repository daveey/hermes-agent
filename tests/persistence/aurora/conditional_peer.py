"""Old-server fixtures reject additive conditional APIs without changing old reads."""
import json


def missing_conditional(handler, body, state):
    if not handler.path.endswith('/conditional/read'):
        return False
    # Keep capability probes separate from the original read/write trace: those
    # assertions still fence publication/replay on the deployed legacy routes.
    if isinstance(state, dict):
        probes = state.setdefault('conditional_requests', [])
    else:
        if not hasattr(state, 'conditional_requests'):
            state.conditional_requests = []
        probes = state.conditional_requests
    probes.append((handler.path, body))
    raw = json.dumps({'detail': 'Not Found'}).encode()
    handler.send_response(404)
    handler.send_header('Content-Type', 'application/json')
    handler.send_header('Content-Length', str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)
    return True
