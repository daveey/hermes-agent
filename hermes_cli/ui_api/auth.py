"""The existing dashboard session credential, without the dashboard app import."""
import hmac

from fastapi import HTTPException


def has_session_token(request) -> bool:
    token = request.app.state.ui_session_token
    header = request.headers.get("x-hermes-session-token", "")
    bearer = request.headers.get("authorization", "")
    return (bool(header) and hmac.compare_digest(header.encode(), token.encode())) or hmac.compare_digest(
        bearer.encode(), f"Bearer {token}".encode())


def require_token(request) -> None:
    """Use the standalone credential or the legacy dashboard's canonical guard."""
    if hasattr(request.app.state, "ui_session_token"):
        if not has_session_token(request):
            raise HTTPException(status_code=401, detail="Unauthorized")
        return
    from hermes_cli.web_server import _require_token
    _require_token(request)
