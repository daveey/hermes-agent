"""Exact relational receipt lookup under one physical Aurora owner."""
from ..core.errors import PermanentStoreError
from .coordination_cp.transaction import CoordinationClient


def read_receipt(client: CoordinationClient, session_id: str) -> str | None:
    result = client.call('runtime/bindings/receipt/read', session_id=session_id)
    if (result.keys() != {'value'}
            or result['value'] is not None and not isinstance(result['value'], str)):
        raise PermanentStoreError('Invalid physical binding receipt observation')
    return result['value']
